"""CLI scaffolding — `aither init` and `aither run` commands.

Usage:
    aither init myproject          # Scaffold a new agent project
    aither run                     # Start the server (reads config.yaml)
    aither run --identity lyra -p 9000
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Optional


def tls_verify(*args, **kwargs):
    from adk._tls import tls_verify as _tls_verify

    return _tls_verify(*args, **kwargs)


def default_node_class(*args, **kwargs):
    from adk.device_class import default_node_class as _default_node_class

    return _default_node_class(*args, **kwargs)


def load_saved_config(*args, **kwargs):
    from adk.config import load_saved_config as _load_saved_config

    return _load_saved_config(*args, **kwargs)


def save_saved_config(*args, **kwargs):
    from adk.config import save_saved_config as _save_saved_config

    return _save_saved_config(*args, **kwargs)


def cmd_image(*args, **kwargs):
    from adk.images import cmd_image as _cmd_image

    return _cmd_image(*args, **kwargs)


def _control_plane() -> str:
    """Base URL of the control plane (the SERVER-RENDERED portal).

    The default was `https://veil.aitherium.com` at 13 sites, and that host
    is a GitHub Pages STATIC export by deliberate design — it serves the
    marketing site and NO API, so every control-plane call against it 404s.
    Measured 2026-09-04:

        veil.aitherium.com   /api/genesis/v1/agent/agents -> 404  (Server: GitHub.com)
        api.aitherium.com /api/genesis/v1/agent/agents -> 401  (route exists, wants auth)

    The visible symptom was NOT a 404. `adk agents ls` folded it into
    "Cloud registry unreachable" and then listed only the local agents, so a
    fleet of healthy running agents read as "no agent named X in the mesh" —
    which sends you to look at the agent, not at the URL. `awrun` dispatch of
    `kind=agent` failed the same way for the same reason.

    Order matches the one site in this file that was already correct, so
    there is now exactly one answer to "where is the control plane".
    """
    from adk.control_plane import control_plane_url
    return control_plane_url()

_AGENT_TEMPLATE = '''\
"""My AitherADK agent."""

import sys

from adk import AitherAgent, tool
from adk.llm import LLMBackendUnreachable

# Windows consoles default to cp1252; a reply with an emoji would crash print().
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

agent = AitherAgent("{name}")


@agent.tool
def hello(name: str) -> str:
    """Greet someone by name."""
    return f"Hello, {{name}}!"


async def main():
    try:
        response = await agent.chat("Say hello to the world")
    except LLMBackendUnreachable as exc:
        raise SystemExit(f"error: {{exc}}")
    print(response.content)


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
'''

_CONFIG_TEMPLATE = """\
# AitherADK agent configuration
# See https://github.com/Aitherium/awdk for docs

identity: {name}
port: 8080

# LLM backend: auto, llamacpp, vllm, openai, anthropic, gateway
llm_backend: auto

# Uncomment to set a specific model
# model: nemotron-orchestrator-8b

# Built-in tools (enabled by default)
builtin_tools: true

# Safety checks (enabled by default)
safety: true

# Required tool packs (auto-loaded at startup)
# required_packs:
#   - codegraph      # free: adk pack install codegraph
#   - git-github     # paid pack: adk pack buy git-github --install

# File tools (file_read / file_write / file_edit / file_list / file_search) are
# confined to THIS folder. List extra folders here to allow them (relative paths
# are relative to this folder):
# files:
#   allowed_roots:
#     - ../shared-data
#   # No boundary at all -- the agent can read and write any file your account
#   # can. Off by default; announced loudly at startup when on.
#   full_machine: false
"""

_TOOLS_TEMPLATE = '''\
"""Custom tools for your agent."""

from adk import tool


@tool
def search_docs(query: str) -> str:
    """Search project documentation."""
    # Replace with your actual implementation
    return f"Found docs matching: {query}"


@tool
def get_status() -> str:
    """Get current project status."""
    return "All systems operational."
'''


def cmd_init(args):
    """Scaffold a new agent project directory."""
    name = args.name or "my-agent"
    target = Path(args.directory or name)

    if target.exists() and any(target.iterdir()):
        print(f"Error: {target} already exists and is not empty.")
        return 1

    target.mkdir(parents=True, exist_ok=True)

    (target / "agent.py").write_text(
        _AGENT_TEMPLATE.format(name=name), encoding="utf-8"
    )
    (target / "config.yaml").write_text(
        _CONFIG_TEMPLATE.format(name=name), encoding="utf-8"
    )
    (target / "tools.py").write_text(
        _TOOLS_TEMPLATE, encoding="utf-8"
    )

    print(f"Created AitherADK project at {target}/")
    print("  agent.py   — Your agent definition")
    print("  config.yaml — Configuration")
    print("  tools.py   — Custom tools")
    print()
    print("Next steps:")
    print(f"  cd {target}")
    print("  adk run              # Start the server")
    print("  python agent.py      # Run directly")
    print()
    print("Using an AI agent? Run `adk agent-prompt` for a copy-paste setup guide.")

    # OpenClaw detection — prompt integration if detected
    openclaw_dir = Path.home() / ".openclaw"
    if openclaw_dir.exists():
        oc_config = {}
        oc_config_path = openclaw_dir / "openclaw.json"
        if oc_config_path.exists():
            try:
                import json
                oc_config = json.loads(oc_config_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass

        aither_integrated = any(
            "aither" in k.lower()
            for k in oc_config.get("mcpServers", {})
        )
        if not aither_integrated:
            print()
            print("  OpenClaw detected! Connect it to AitherOS agents:")
            print("  adk integrate openclaw")

    return 0


#: A template directory may carry this file: its lines are printed as the
#: "Next steps" of `adk new <template>` and the file itself is not copied.
_TEMPLATE_NEXT_STEPS = ".adk-next-steps"


def cmd_new(args):
    """Scaffold a complete project from a bundled template — e.g. `adk new deep-research`.

    Templates live in adk/templates/<name>/ and are copied verbatim. Unlike `adk init`
    (a minimal stub), these are full, runnable apps (a pack + a server + a web UI).
    """
    import shutil

    templates_dir = Path(__file__).resolve().parent / "templates"
    src = templates_dir / args.template
    if not src.is_dir() or not any(src.iterdir()):
        available = sorted(
            p.name for p in templates_dir.iterdir()
            if p.is_dir() and ((p / "serve.py").exists() or (p / _TEMPLATE_NEXT_STEPS).exists())
        ) if templates_dir.is_dir() else []
        print(f"Unknown template '{args.template}'.")
        if available:
            print(f"Available templates: {', '.join(available)}")
        return 1

    target = Path(args.directory or args.template)
    if target.exists() and any(target.iterdir()):
        print(f"Error: {target} already exists and is not empty.")
        return 1

    shutil.copytree(src, target, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules",
                                                  _TEMPLATE_NEXT_STEPS))
    print(f"Created '{args.template}' at {target}/")
    print()
    print("Next steps:")
    print(f"  cd {target}")
    # A template that is not a Python app (flue is a Node project) names its own
    # commands; printing `pip install -r requirements.txt` for it would be a lie.
    steps_file = src / _TEMPLATE_NEXT_STEPS
    if steps_file.is_file():
        for line in steps_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                print(f"  {line.rstrip()}")
    else:
        print("  pip install -r requirements.txt")
        print("  python serve.py        # opens a browser; paste your LLM key in the UI")
    return 0


def _scaffold_standalone_app(
    *,
    name: str,
    slug: str,
    output: str,
    company: str = "",
    industry: str = "general",
    description: str = "",
    color: str = "#6366f1",
    llm_provider: str = "aitheros",
    force: bool = False,
) -> int:
    """Built-in offline scaffold generating a runnable FastAPI + AitherAgent app."""
    target = Path(output)
    if target.exists() and any(target.iterdir()) and not force:
        print(f"Error: {target} already exists and is not empty (use --force to overwrite).")
        return 1

    target.mkdir(parents=True, exist_ok=True)
    desc = description or f"{name} — AitherADK FastAPI agent application"
    backend = "auto" if llm_provider in ("aitheros", "portal", "") else llm_provider

    agent_py = f'''"""Agent definition for {name}."""

from __future__ import annotations

import os

from adk import AitherAgent
from adk.config import Config

APP_NAME = {json.dumps(name)}
APP_SLUG = {json.dumps(slug)}
APP_DESCRIPTION = {json.dumps(desc)}


def build_agent() -> AitherAgent:
    """Build the AitherAgent from env/config (supports local, cloud APIs, and Google AI Plan OAuth)."""
    cfg = Config.from_env()
    if cfg.llm_backend == "auto" and {json.dumps(backend)} != "auto":
        cfg.llm_backend = {json.dumps(backend)}
    return AitherAgent(
        APP_SLUG,
        config=cfg,
        system_prompt=(
            f"You are {{APP_NAME}}. {{APP_DESCRIPTION}} "
            "Be concise, accurate, and use your tools when helpful."
        ),
    )


agent = build_agent()


@agent.tool
def app_info() -> dict[str, str]:
    """Return metadata about this application."""
    return {{
        "name": APP_NAME,
        "slug": APP_SLUG,
        "description": APP_DESCRIPTION,
        "backend": os.getenv("AITHER_LLM_BACKEND", {json.dumps(backend)}),
        "model": os.getenv("AITHER_MODEL", "auto"),
    }}
'''

    app_py = f'''"""FastAPI entrypoint for {name}."""

from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from agent import APP_DESCRIPTION, APP_NAME, APP_SLUG, agent

app = FastAPI(title=APP_NAME, description=APP_DESCRIPTION)


class ChatRequest(BaseModel):
    message: str = ""
    prompt: str = ""


@app.get("/health")
async def health() -> dict[str, Any]:
    return {{"status": "ok", "app": APP_SLUG, "name": APP_NAME}}


@app.post("/chat")
async def chat(req: ChatRequest) -> dict[str, Any]:
    text = (req.message or req.prompt or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="message is required")
    resp = await agent.chat(text)
    return {{
        "response": resp.content,
        "model": getattr(resp, "model", None) or os.getenv("AITHER_MODEL", "auto"),
    }}


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
'''

    config_yaml = (
        f"# {name} — AitherADK application configuration\n"
        f"identity: {slug}\n"
        f"name: {json.dumps(name)}\n"
        f"company: {json.dumps(company)}\n"
        f"industry: {json.dumps(industry)}\n"
        f"description: {json.dumps(desc)}\n"
        f"color: {json.dumps(color)}\n"
        f"port: 8080\n"
        f"# Backend: auto, vllm, llamacpp, bonsai-local, local-bridge, gateway,\n"
        f"#          openai, anthropic, gemini, google-ai-plan, deepseek, openrouter, moonshot\n"
        f"llm_backend: {backend}\n"
        f"builtin_tools: true\n"
    )

    requirements_txt = (
        "awdk>=4.0.0\n"
        "fastapi>=0.110.0\n"
        "uvicorn[standard]>=0.29.0\n"
        "pydantic>=2.0.0\n"
    )

    dockerfile = (
        "FROM python:3.12-slim\n"
        "WORKDIR /app\n"
        "COPY requirements.txt .\n"
        "RUN pip install --no-cache-dir -r requirements.txt\n"
        "COPY . .\n"
        "EXPOSE 8080\n"
        'CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]\n'
    )

    compose_yml = (
        "services:\n"
        f"  {slug}:\n"
        "    build: .\n"
        "    ports:\n"
        '      - "${PORT:-8080}:8080"\n'
        "    environment:\n"
        f'      - AITHER_LLM_BACKEND=${{AITHER_LLM_BACKEND:-{backend}}}\n'
        '      - AITHER_LLM_BASE_URL=${AITHER_LLM_BASE_URL:-}\n'
        '      - AITHER_MODEL=${AITHER_MODEL:-}\n'
        '      - AITHER_API_KEY=${AITHER_API_KEY:-}\n'
        '      - OPENAI_API_KEY=${OPENAI_API_KEY:-}\n'
        '      - ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY:-}\n'
        '      - GEMINI_API_KEY=${GEMINI_API_KEY:-}\n'
        '      - DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY:-}\n'
        '      - OPENROUTER_API_KEY=${OPENROUTER_API_KEY:-}\n'
        '      - MOONSHOT_API_KEY=${MOONSHOT_API_KEY:-}\n'
        '      - AITHER_LOCAL_BRIDGE_URL=${AITHER_LOCAL_BRIDGE_URL:-}\n'
        '      - AITHER_GOOGLE_AI_PLAN_CLIENT_ID=${AITHER_GOOGLE_AI_PLAN_CLIENT_ID:-}\n'
        '      - AITHER_GOOGLE_AI_PLAN_CLIENT_SECRET=${AITHER_GOOGLE_AI_PLAN_CLIENT_SECRET:-}\n'
        "    extra_hosts:\n"
        '      - "host.docker.internal:host-gateway"\n'
    )

    readme_md = (
        f"# {name}\n\n"
        f"{desc}\n\n"
        "## Run locally\n\n"
        "```bash\n"
        "pip install -r requirements.txt\n"
        "python app.py\n"
        "```\n\n"
        "## Backends\n\n"
        "- **Local (`awnode` / AitherBits / llama.cpp):**\n"
        "  `export AITHER_LLM_BACKEND=vllm AITHER_LLM_BASE_URL=http://127.0.0.1:8090/v1 AITHER_MODEL=aitherbits-4b-v3-omni`\n"
        "- **Cloud APIs (OpenAI / Anthropic / Gemini / OpenRouter / DeepSeek / Gateway):**\n"
        "  `export AITHER_LLM_BACKEND=anthropic ANTHROPIC_API_KEY=sk-ant-...` (or `OPENAI_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`)\n"
        "- **Google AI Plan / Antigravity OAuth + `:8287` local bridge:**\n"
        "  `adk auth google-ai-plan --set-default` or `export AITHER_LLM_BACKEND=local-bridge AITHER_LOCAL_BRIDGE_URL=http://127.0.0.1:8287/v1`\n\n"
        "## Test\n\n"
        "```bash\n"
        "curl http://127.0.0.1:8080/health\n"
        'curl -X POST http://127.0.0.1:8080/chat '
        '-H "Content-Type: application/json" '
        '-d \'{"message": "Hello!"}\'\n'
        "```\n\n"
        "## Run with Docker\n\n"
        "```bash\n"
        "# Example with local awnode on host :8090:\n"
        "AITHER_LLM_BASE_URL=http://host.docker.internal:8090/v1 docker compose up --build\n"
        "# Example with a cloud API key:\n"
        "AITHER_LLM_BACKEND=openai OPENAI_API_KEY=sk-... docker compose up --build\n"
        "```\n"
    )

    (target / "agent.py").write_text(agent_py, encoding="utf-8")
    (target / "app.py").write_text(app_py, encoding="utf-8")
    (target / "config.yaml").write_text(config_yaml, encoding="utf-8")
    (target / "requirements.txt").write_text(requirements_txt, encoding="utf-8")
    (target / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    (target / "docker-compose.yml").write_text(compose_yml, encoding="utf-8")
    (target / "README.md").write_text(readme_md, encoding="utf-8")

    print(f"Created standalone FastAPI + AitherAgent app '{name}' -> {target}/")
    print("  agent.py           — AitherAgent definition & tools")
    print("  app.py             — FastAPI server (/health, /chat)")
    print("  config.yaml        — App & backend configuration")
    print("  requirements.txt   — Python dependencies")
    print("  Dockerfile         — Container build definition")
    print("  docker-compose.yml — Local / cloud / OAuth container runner")
    print()
    print("Next steps:")
    print(f"  cd {output}")
    print("  pip install -r requirements.txt")
    print("  python app.py")
    print()
    print("Or run in Docker:")
    print(f"  cd {output}")
    print("  docker compose up --build")
    return 0


def cmd_create_app(args):
    """Scaffold a full awkit workspace app (or built-in FastAPI + AitherAgent fallback)."""
    import subprocess as _sp

    slug = args.subdomain or re.sub(r"[^a-z0-9-]", "-", args.name.lower().strip()).strip("-")[:30]
    slug = slug or "my-app"
    output = args.output or f"./{slug}"

    # Locate scaffold.py — check several known paths
    env_scaffold = os.environ.get("AITHER_WORKSPACE_SCAFFOLD", "").strip()
    scaffold_candidates = [
        *([Path(env_scaffold)] if env_scaffold else []),
        # Relative to repo root on local dev
        Path(__file__).resolve().parents[2] / "AitherOS" / "apps" / "WorkspaceRuntime" / "scaffold.py",
        # Sibling directory (standalone workspace)
        Path.cwd() / "WorkspaceRuntime" / "scaffold.py",
    ]

    scaffold_path = None
    for candidate in scaffold_candidates:
        if candidate.exists():
            scaffold_path = candidate
            break

    if not scaffold_path:
        # Optional override: download scaffold.py if explicitly configured
        dl_url = os.environ.get("AITHER_WORKSPACE_SCAFFOLD_URL", "").strip()
        if dl_url:
            print("WorkspaceRuntime scaffold not found locally — downloading...")
            import tempfile
            import urllib.request
            try:
                tmp = Path(tempfile.mkdtemp()) / "scaffold.py"
                urllib.request.urlretrieve(dl_url, str(tmp))
                scaffold_path = tmp
                print(f"  Downloaded to {tmp}")
            except Exception as e:
                print(f"Note: Could not download WorkspaceRuntime scaffold ({e}); "
                      "using built-in FastAPI + AitherAgent scaffold.")
        if not scaffold_path:
            return _scaffold_standalone_app(
                name=args.name,
                slug=slug,
                output=output,
                company=getattr(args, "company", "") or "",
                industry=getattr(args, "industry", "general") or "general",
                description=getattr(args, "description", "") or "",
                color=getattr(args, "color", "#6366f1") or "#6366f1",
                llm_provider=getattr(args, "llm_provider", "aitheros") or "aitheros",
                force=bool(getattr(args, "force", False)),
            )

    # Build scaffold.py arguments
    cmd = [
        sys.executable, str(scaffold_path),
        "--name", args.name,
        "--output", output,
        "--subdomain", slug,
        "--llm-provider", args.llm_provider,
    ]
    if args.company:
        cmd += ["--company", args.company]
    if args.industry:
        cmd += ["--industry", args.industry]
    if args.description:
        cmd += ["--description", args.description]
    if args.color:
        cmd += ["--color", args.color]
    if args.force:
        cmd.append("--force")

    print(f"Scaffolding '{args.name}' -> {output}")
    print()
    result = _sp.run(cmd)
    if result.returncode == 0:
        print()
        print("Next: connect to AitherOS backend for inference:")
        print(f"  cd {output}")
        print("  .DEPLOYMENT/scripts/compose.sh aitheros -f docker-compose.yml up -d")
        print()
        print("Or standalone (local LLM):")
        print(f"  cd {output}")
        print("  docker compose up -d")
    return result.returncode


def cmd_ssh_cert(args):
    """Fetch a short-lived SSH certificate from the AitherCert SSH CA.

    Signs your SSH public key with the tenant SSH CA (the one whose public key
    is registered in GitHub org settings -> SSH certificate authorities) and
    installs the certificate next to the private key, where OpenSSH picks it
    up automatically. Renewal = re-run this command.

    Passphrase resolution order (never echoed, never stored by adk):
      1. $AITHER_SSH_CA_PASSPHRASE
      2. interactive prompt (getpass)
    """
    import getpass

    import requests

    key_path = Path(getattr(args, "key", None)
                    or os.path.expanduser("~/.ssh/id_ed25519.pub"))
    if not key_path.name.endswith(".pub"):
        print(f"--key must point at a PUBLIC key (.pub): {key_path}")
        return 1
    if not key_path.exists():
        print(f"Public key not found: {key_path} (generate one: ssh-keygen -t ed25519)")
        return 1
    public_key = key_path.read_text().strip()

    github_user = getattr(args, "github_user", None)
    if not github_user:
        cfg = load_saved_config()
        github_user = cfg.get("github_username") or ""
    if not github_user:
        print("No GitHub username. Pass --github-user <login>.")
        return 1

    base = (getattr(args, "cert_url", None)
            or os.environ.get("AITHER_CERT_URL", "https://localhost:8113")).rstrip("/")
    passphrase = os.environ.get("AITHER_SSH_CA_PASSPHRASE") or getpass.getpass(
        "SSH CA passphrase: ")
    if not passphrase:
        print("A passphrase is required (the CA signs nothing without it).")
        return 1

    body = {
        "passphrase": passphrase,
        "public_key": public_key,
        "github_username": github_user,
        "ttl_hours": int(getattr(args, "ttl_hours", 24) or 24),
    }
    try:
        resp = requests.post(f"{base}/ssh-ca/sign", json=body,
                             timeout=60, verify=tls_verify())
    except requests.RequestException as e:
        print(f"SSH CA unreachable at {base}: {e}")
        return 1
    if resp.status_code == 403:
        print("Wrong SSH CA passphrase (fail-closed; nothing was issued).")
        return 1
    if resp.status_code == 404:
        print("No SSH CA exists yet — create it first: POST /ssh-ca/create on AitherCert.")
        return 1
    if resp.status_code != 200:
        print(f"Signing failed: HTTP {resp.status_code}: {resp.text[:300]}")
        return 1

    data = resp.json()
    cert_path = key_path.with_name(key_path.name[:-len(".pub")] + "-cert.pub")
    cert_path.write_text(data["certificate"] + "\n")
    print(f"Certificate installed: {cert_path}")
    print(f"  github user: {data.get('github_username', github_user)}")
    print(f"  serial:      {data.get('serial', '?')}")
    print(f"  valid until: {data.get('valid_until', '?')}")
    print("OpenSSH picks the cert up automatically. Verify: ssh -T git@github.com")
    return 0


def cmd_ssh(args):
    """Open a raw interactive terminal into a prod/dev environment via the tunnel.

    Self-contained websocket-PTY client (POSIX): reuses the SAME server gateway as
    `aither connect` — wss://<tunnel>/tunnel/ssh?token=<jwt>[&container=<ws>] — and the
    same JSON frame protocol. The PTY is server-side (tmux-backed), so no local pty
    lib is needed; we just put the local TTY in raw mode and shuttle frames.
    Ctrl-Q detaches (leaves the session running for reconnect).
    """
    import asyncio
    import json as _json
    from urllib.parse import urlencode

    container = getattr(args, "container", None) or getattr(args, "container_opt", None)
    tunnel = getattr(args, "tunnel_url", None) or "tunnel.aitherium.com"
    host = tunnel.replace("https://", "").replace("wss://", "").replace("http://", "").rstrip("/")

    cfg = load_saved_config()
    # Prefer the device-flow access_token (a real JWT the tunnel validates at
    # /identity/auth/me); fall back to an API key / env.
    token = (cfg.get("access_token") or cfg.get("api_key")
             or os.environ.get("AITHER_API_KEY", ""))
    if not token:
        print("Not authenticated. Run: adk login")
        return 1
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("adk shell needs an interactive terminal (TTY).")
        return 1
    if os.name != "posix":
        print("adk shell raw mode is POSIX-only. On Windows use: aither connect")
        return 1
    try:
        import signal
        import termios
        import tty

        import websockets
    except ImportError:
        print("adk shell needs the 'websockets' package: pip install websockets")
        return 1

    qs = {"token": token}
    if container:
        qs["container"] = container
    url = f"wss://{host}/tunnel/ssh?{urlencode(qs)}"
    print(f"  connecting to {container or host} … (Ctrl-Q to detach)")

    async def _run():
        async with websockets.connect(url, max_size=None) as ws:
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            tty.setraw(fd)
            loop = asyncio.get_event_loop()

            async def _send_size():
                cols, rows = os.get_terminal_size()
                await ws.send(_json.dumps({"type": "resize", "cols": cols, "rows": rows}))

            try:
                loop.add_signal_handler(
                    signal.SIGWINCH, lambda: asyncio.ensure_future(_send_size()))
            except (NotImplementedError, RuntimeError):
                pass
            await _send_size()

            async def _pump_stdin():
                reader = asyncio.StreamReader()
                await loop.connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
                while True:
                    data = await reader.read(1024)
                    if not data:
                        break
                    if data == b"\x11":  # Ctrl-Q → detach
                        await ws.close()
                        break
                    await ws.send(_json.dumps(
                        {"type": "input", "data": data.decode("utf-8", "replace")}))

            async def _pump_ws():
                async for raw in ws:
                    msg = _json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "output":
                        sys.stdout.write(msg.get("data", ""))
                        sys.stdout.flush()
                    elif mtype == "ping":
                        await ws.send(_json.dumps({"type": "pong"}))

            try:
                done, pending = await asyncio.wait(
                    [asyncio.create_task(_pump_stdin()), asyncio.create_task(_pump_ws())],
                    return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)

    try:
        asyncio.run(_run())
    except websockets.exceptions.ConnectionClosed as exc:
        code = getattr(exc, "code", None)
        if code == 4003:
            print("\nTerminal access denied (your role lacks the 'terminal' capability).")
            return 13
        if code == 4001:
            print("\nAuthentication failed — run: adk login")
            return 1
        if code == 4004:
            print("\nContainer not running.")
            return 1
    except Exception as exc:  # noqa: BLE001
        print(f"\nconnect failed: {exc}")
        return 1
    return 0


def cmd_workspace(args):
    """Manage dev workspaces on AitherOS tunnel."""
    import json as _json
    import urllib.request
    import urllib.error

    ws_cmd = getattr(args, "ws_command", None)
    if not ws_cmd:
        print("Usage: adk workspace [create|bundle|list|submit|scopes]")
        return 1

    # Load auth token
    cfg = load_saved_config()
    token = cfg.get("api_key") or cfg.get("access_token") or os.environ.get("AITHER_API_KEY", "")
    if not token and ws_cmd != "scopes":
        print("Error: Not authenticated. Run: adk login")
        return 1

    tunnel_url = getattr(args, "tunnel_url", "https://tunnel.aitherium.com")

    def _api(method, path, body=None):
        """Make authenticated request to tunnel API."""
        url = f"{tunnel_url}{path}"
        data = _json.dumps(body).encode() if body else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            # Cloudflare's bot screen answers the default Python-urllib agent 403
            # before the tunnel ever sees the request.
            "User-Agent": "adk-workspace",
        })
        import ssl
        # Verify. The tunnel serves a public-CA cert; tls_verify() also trusts the
        # AitherNet CA for a self-hosted tunnel. CERT_NONE here exposed the bearer.
        _verify = tls_verify()
        ctx = (ssl.create_default_context(cafile=_verify) if isinstance(_verify, str)
               else ssl.create_default_context())
        if _verify is False:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
                return _json.loads(resp.read()), resp.status
        except urllib.error.HTTPError as e:
            try:
                err_body = _json.loads(e.read())
            except (ValueError, OSError):
                err_body = {"detail": str(e)}
            return err_body, e.code

    if ws_cmd == "scopes":
        scopes = {
            "fullstack": "Full monorepo + AitherZero (admin/developer)",
            "frontend": "AitherVeil + packages",
            "backend": "lib + services + config + tests",
            "app-crm": "Custom app + awkit",
            "app-bot": "Custom bot app + awkit",
            "veil": "AitherVeil + all packages",
            "portal": "AitherVeil + awkit + desktop-core",
            "node": "awnode (standalone + monorepo)",
            "connect": "Awconnect",
            "shell": "AitherShell (standalone + monorepo)",
            "adk": "awdk (this package)",
            "desktop": "legacy AitherDesktop source + Veil + packages (not Desk)",
            "creative": "Canvas-Studio + creative services",
            "gpu": "VRAM-Sentinel + GPU services",
            "custom-app-dev": "custom apps + awkit (indie devs)",
        }
        print("Available workspace scopes:")
        print()
        for name, desc in scopes.items():
            print(f"  {name:20s} {desc}")
        print()
        print("Usage: adk workspace create --scope app-crm")
        return 0

    if ws_cmd == "create":
        scope = getattr(args, "scope", "fullstack")
        print(f"Creating cloud workspace (scope: {scope})...")
        data, status = _api("POST", "/tunnel/developer/workspace", {
            "scope_template": scope,
        })
        if status >= 400:
            print(f"Error ({status}): {data.get('detail', data.get('error', 'Unknown'))}")
            return 1
        print(f"  Container: {data.get('container_name', 'unknown')}")
        print(f"  Terminal:  {data.get('terminal_url', 'N/A')}")
        print(f"  VS Code:   {data.get('code_server_url', 'N/A')}")
        print(f"  Branch:    {data.get('branch', 'develop')}")
        print(f"  Scope:     {data.get('scope_template', scope)}")
        print()
        print("Connect via SSH:")
        print(f"  ssh dev@tunnel.aitherium.com -p {data.get('ssh_port', '22')}")
        print()
        print("Or open the terminal in browser:")
        print(f"  {data.get('terminal_url', tunnel_url)}")
        return 0

    if ws_cmd == "bundle":
        scope = getattr(args, "scope", "fullstack")
        output = getattr(args, "output", "aitheros-devws.zip")
        print(f"Downloading workspace bundle (scope: {scope})...")
        url = f"{tunnel_url}/tunnel/developer/workspace/bundle?scope={scope}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=60) as resp:
                with open(output, "wb") as f:
                    f.write(resp.read())
            print(f"  Saved: {output}")
            print()
            print("Next steps:")
            print(f"  unzip {output}")
            print("  cd aitheros-devws-*/")
            print("  docker compose up -d")
            return 0
        except urllib.error.HTTPError as e:
            print(f"Error ({e.code}): {e.reason}")
            return 1

    if ws_cmd == "list":
        data, status = _api("GET", "/tunnel/developer/workspaces")
        if status >= 400:
            print(f"Error ({status}): {data.get('detail', 'Unknown')}")
            return 1
        workspaces = data.get("workspaces", [])
        if not workspaces:
            print("No active workspaces.")
            return 0
        print(f"Active workspaces ({len(workspaces)}):")
        for ws in workspaces:
            name = ws.get("container_name", ws.get("name", "?"))
            scope = ws.get("scope_template", "?")
            status_str = ws.get("status", "?")
            print(f"  {name:40s} scope={scope:15s} status={status_str}")
        return 0

    if ws_cmd == "submit":
        message = getattr(args, "message", "")
        workspace = getattr(args, "workspace", "")
        if not workspace:
            # Auto-detect: check if we're inside a dev workspace container
            workspace = os.environ.get("DEV_SESSION_ID", "")
            if not workspace:
                # Try container hostname
                import socket
                hostname = socket.gethostname()
                if hostname.startswith("aitheros-devws-"):
                    workspace = hostname
        if not workspace:
            print("Error: --workspace required (or run from inside a dev workspace)")
            return 1
        print(f"Submitting changes from {workspace}...")
        data, status = _api("POST", "/tunnel/developer/workspace/submit-changes", {
            "workspace": workspace,
            "message": message,
        })
        if status >= 400:
            print(f"Error ({status}): {data.get('detail', data.get('error', 'Unknown'))}")
            return 1
        print(f"  Status: {data.get('status', '?')}")
        if data.get("pr_url"):
            print(f"  PR: {data['pr_url']}")
        for step in data.get("steps", []):
            icon = "+" if step["status"] == "success" else "x" if step["status"] == "failed" else "."
            print(f"  [{icon}] {step['name']}: {step.get('detail', '')}")
        return 0

    print(f"Unknown workspace command: {ws_cmd}")
    return 1


def cmd_run(args):
    """Start the agent server.

    In a project directory (``agent.py`` from ``adk init``) this serves THAT
    project's agent with the tools it registers. An explicit ``--identity`` that
    names a different agent, ``--fleet`` and ``--agents`` keep their old meaning.
    """
    from adk.project import ProjectAgentError, load_project_agent, project_agent_path
    from adk.server import main as server_main

    bot_dir = getattr(args, "bot", None)
    project_agent = None
    if not bot_dir and not args.fleet and not args.agents and project_agent_path() is not None:
        # The project agent builds its own Config at import, so the overrides have
        # to be in the environment before agent.py runs.
        if args.backend:
            os.environ["AITHER_LLM_BACKEND"] = args.backend
        if args.model:
            os.environ["AITHER_MODEL"] = args.model
        try:
            project_agent = load_project_agent(want=args.identity or "")
        except ProjectAgentError as exc:
            print(f"Error: {exc}")
            return 1
        if project_agent is not None:
            try:
                _count = len(project_agent._tools.list_tools())
            except Exception:  # noqa: BLE001 - the count is a courtesy line
                _count = 0
            print(f"Project agent: {project_agent.name} (from agent.py, {_count} tools)")
        else:
            print(f"Note: agent.py does not define an agent named {args.identity!r}; "
                  "serving that identity without the project's tools.")
    # Re-inject args into sys.argv for server's argparse
    sys_args = ["aither-serve"]
    if args.identity:
        sys_args += ["--identity", args.identity]
    if args.port:
        sys_args += ["--port", str(args.port)]
    if args.host:
        sys_args += ["--host", args.host]
    if args.backend:
        sys_args += ["--backend", args.backend]
    if args.model:
        sys_args += ["--model", args.model]
    if args.fleet:
        sys_args += ["--fleet", args.fleet]
    if args.agents:
        sys_args += ["--agents", args.agents]
    if bot_dir:
        sys_args += ["--bot", str(bot_dir)]
    if getattr(args, "bot_backend", None):
        sys_args += ["--bot-backend", str(args.bot_backend)]
    if getattr(args, "bot_prefix", None):
        sys_args += ["--bot-prefix", str(args.bot_prefix)]
    _export_crystal_env(args)

    sys.argv = sys_args
    server_main(agent=project_agent)


def _export_crystal_env(args) -> None:
    """``--crystal SCOPE`` -> ADK_CRYSTAL_* so every Agent the server builds binds
    ``adk.crystal.build_crystal`` (see ``adk.crystal.crystal_from_env``)."""
    scope = str(getattr(args, "crystal", "") or "").strip()
    if not scope:
        return
    if len(scope.split(":")) != 3 or not all(scope.split(":")):
        raise SystemExit(f"--crystal {scope!r}: an awm scope is tenant:user:project")
    os.environ["ADK_CRYSTAL_SCOPE"] = scope
    if getattr(args, "crystal_db", ""):
        os.environ["ADK_CRYSTAL_DB"] = args.crystal_db
    if getattr(args, "crystal_graph", ""):
        os.environ["ADK_CRYSTAL_GRAPH_ROOT"] = args.crystal_graph
    if getattr(args, "crystal_no_embed", False):
        os.environ["ADK_CRYSTAL_NO_EMBED"] = "1"


def _sync_entitled_packs_quiet() -> None:
    """Run a license-driven pack sync (best-effort) and print a one-line result.

    Shared by `adk up` startup. Resolves the portal + saved token like
    `adk pack sync`; a portal/auth absence is a no-op, never a hard error.
    """
    from adk.shell.plugins.builtins.packs import PacksPlugin

    plugin = PacksPlugin()
    portal = (
        os.environ.get("AITHER_PORTAL_URL")
        or os.environ.get("AITHER_ELYSIUM_URL")
        or "https://api.aitherium.com"
    ).rstrip("/")
    plugin._base_url = portal
    cfg = load_saved_config()
    token = cfg.get("api_key") or cfg.get("access_token") or os.environ.get("AITHER_API_KEY", "")
    if not token:
        return  # not authenticated → nothing to converge
    plugin.auth.set_auth(token, cfg.get("tenant_id"))
    result = plugin._sync([])
    # Print only the summary line to keep startup output tight.
    first_line = (result or "").strip().splitlines()
    if first_line:
        print(f"  packs: {first_line[1] if len(first_line) > 1 else first_line[0]}")


def cmd_stack(args):
    """Unified AitherOS local stack setup/sync/status, plus legacy consumer stack.

    Subcommands:
    - up: Sync packages/CLI/hooks, start local daemons (:8362/:8090), rebalance personas
    - sync: Sync editable packages, awsh dist/, awconnect check, and hooks
    - status: Read-only health & parity table across the full local stack
    - default (or bare `adk stack`): Supervise AitherRoom (:8350) + local llama.cpp
    - qdrant: Local Qdrant for graph memory (requires Docker)
    """
    stack_cmd = getattr(args, "stack_command", None)
    if isinstance(stack_cmd, str) and stack_cmd in ("up", "sync", "status"):
        from adk.stack_setup import cmd_stack_setup
        return cmd_stack_setup(args)

    # Handle "adk stack qdrant" for Qdrant provisioning (supports both subparser
    # `stack_command == "qdrant"` and legacy `args.service == "qdrant"`).
    service = (
        stack_cmd
        if isinstance(stack_cmd, str) and stack_cmd
        else (getattr(args, "service", "default") or "default")
    )
    if service == "qdrant":
        print()
        print("Provisioning local Qdrant for graph memory...")
        success, url, api_key = _provision_qdrant()
        if success:
            print(f"  [+] Qdrant URL: {url}")
            print("  [+] API key saved to ~/.aither/config.yaml")
            print()
            print("  Configuration:")
            print(f"    AITHER_FLEET_QDRANT_URL={url}")
            print("    AITHER_FLEET_QDRANT_API_KEY=<qdrant_api_key in ~/.aither/config.yaml>")
            print()
            print("  Ready to use in graph_memory. Run 'adk status' to verify.")
            return 0
        # Provisioning failed — a non-zero exit so the caller/CI can detect it
        # (gate finding: never report a failed setup as success).
        print("  [!] Qdrant provisioning failed. Manual setup required.")
        return 1

    from adk.process_supervisor import ProcessSpec, ProcessSupervisor, resolve_room_launch_target

    # Converge entitled packs first so the agent comes up with everything the
    # customer has bought (a portal purchase → `adk up` → packs present). Opt-out
    # with --no-sync; never block startup if the portal is unreachable.
    if not getattr(args, "no_sync", False):
        try:
            _sync_entitled_packs_quiet()
        except Exception as e:  # noqa: BLE001
            print(f"  (pack sync skipped: {e})")

    supervisor = ProcessSupervisor()

    # Gather specs
    specs = []

    # Room service (if launch target resolvable)
    # Resolution order: env var → installed package → repo checkout → binary
    room_target = resolve_room_launch_target()
    if room_target:
        # Determine if target is a binary or a Python module
        target_path = Path(room_target)
        if target_path.exists() and target_path.is_file():
            # Binary: run directly
            room_spec = ProcessSpec(
                name="AitherRoom",
                argv=[str(target_path)],
                port=8350,
                health_url="http://127.0.0.1:8350/health",
                description="Company agent room service (binary)",
            )
        else:
            # Python module: run via uvicorn
            room_spec = ProcessSpec(
                name="AitherRoom",
                argv=[
                    sys.executable,
                    "-m",
                    "uvicorn",
                    room_target,
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8350",
                ],
                port=8350,
                health_url="http://127.0.0.1:8350/health",
                description="Company agent room service (Python)",
            )
        specs.append(room_spec)
    else:
        print("Warning: AitherRoom not found — Room service will not start.")
        print("Tried: 1) cached in ~/.aither/bin/, 2) download from GitHub,")
        print("       3) bundled in adk/room_binaries/<platform>/.")
        print(
            "Ensure CI populates bundled binaries or set "
            "AITHER_ROOM_LAUNCH_TARGET to a dev module path."
        )

    # Local llama.cpp server (if `adk setup llamacpp` installed one)
    from adk import local_model_server as _lms
    _local = _lms.find_local_model_server()
    if _local is not None:
        _base = _local["inference_url"].rstrip("/")
        _root = _base[: -len("/v1")] if _base.endswith("/v1") else _base
        try:
            _port = int(_root.rsplit(":", 1)[1])
        except (IndexError, ValueError):
            _port = 0
        specs.append(ProcessSpec(
            name="llama.cpp",
            argv=list(_local["argv"]),
            port=_port,
            health_url=f"{_root}/health",
            description="Local model serving (llama-server)",
        ))

    if not specs:
        print("Error: No services available to start.")
        print("Ensure Room is available; run 'adk setup llamacpp' for local models.")
        return 1

    # Start supervision
    print()
    print("Starting AitherOS consumer stack...")
    print()
    supervisor.supervise(specs, interval=10)


def _render_phone_access(public_url: str, token: str) -> str:
    """Build the phone-ready SECURE chat URL (+ QR) for a tunnelled agent.

    The bearer rides in the URL fragment (``#k=…``) so the browser never sends it
    to the server or writes it to logs, yet the chat page can still call the
    bearer-gated ``/chat/stream``. Anyone who opens the tunnel URL WITHOUT the
    fragment hits 401 — the publicly-exposed surface stays fail-closed.

    The QR uses Unicode block characters; on a terminal whose encoding can't
    represent them (e.g. a legacy cp1252 Windows console) it is silently dropped
    and only the (ASCII) URL is shown, so this never crashes the caller.
    """
    phone_url = f"{public_url.rstrip('/')}/#k={token}"
    lines = [
        "",
        "     Phone access (open on any device - the token is in the link,",
        "     never sent in a header or logged; without it the URL is 401):",
        f"       {phone_url}",
    ]
    from adk.term_qr import qr_lines

    block = qr_lines(phone_url)  # [] without qrcode or on a console that can't render it
    if block:
        lines.append("")
        lines.extend("       " + ln for ln in block)
    return "\n".join(lines)


def _email_tunnel_link(to: str, name: str, phone_url: str, public_url: str,
                       quiet: bool = False) -> bool:
    """Best-effort: email the phone-ready access link to a configured address.

    Uses the ADK MailRelay (configured once via a provider preset / SMTP creds).
    Never raises and never blocks ``adk up``; prints a short status unless quiet.
    """
    def _note(msg: str) -> None:
        if not quiet:
            print(msg)

    try:
        from adk.smtp import get_mail_relay
        relay = get_mail_relay()
        if not relay.is_configured:
            _note("  [!] Email not sent — SMTP not configured "
                  "(configure a provider first, e.g. gmail/resend/sendgrid).")
            return False
        cfg = relay.get_config(redact=False)
        sender = cfg.get("from_addr") or cfg.get("username", "")
        subject = f"Your Aither agent '{name}' is live"
        body = (f"Your agent '{name}' is running and reachable from anywhere.\n\n"
                f"Open on your phone (the access token is in the link):\n{phone_url}\n\n"
                f"Public URL: {public_url}\n")
        html = (f"<p>Your agent <b>{name}</b> is live. Tap to chat from your phone:</p>"
                f'<p><a href="{phone_url}" style="display:inline-block;padding:10px 18px;'
                f'background:#3b82f6;color:#fff;border-radius:8px;text-decoration:none">'
                f"Open {name}</a></p>"
                f'<p style="color:#888;font-size:12px">The access token is embedded in this '
                f"link - treat it like a password. Public URL: {public_url}</p>")
        row = {"from_addr": sender, "to_addr": to, "subject": subject,
               "body": body, "html": html, "attachments": "[]", "agent": name}
        ok, err = relay._send_direct(row)
        _note(f"  [+] Access link emailed to {to}" if ok else f"  [!] Email not sent: {err}")
        return ok
    except Exception as e:  # noqa: BLE001 — email is best-effort, never blocks up
        _note(f"  [!] Email not sent: {e}")
        return False


def _up_health_timeout() -> float:
    """Seconds `adk up` waits for the new agent to answer /health (ADK_UP_HEALTH_TIMEOUT)."""
    try:
        value = float(os.environ.get("ADK_UP_HEALTH_TIMEOUT", "") or 240)
    except ValueError:
        return 240.0
    return value if value > 0 else 240.0


def _resolve_up_reach(reach_arg: str) -> tuple[str, str]:
    """Resolve ``--reach`` for ``adk up`` into ``(reach, mesh_overlay_ip)``.

    When ``reach_arg`` is ``"auto"`` (default), prefer the node's live Tailnet
    overlay IP (``100.64.0.0/10``) so Tailnet-connected nodes register a stable
    mesh endpoint instead of an ephemeral ``trycloudflare.com`` quick-tunnel.
    Explicit ``"tunnel"`` forces Cloudflare tunnel; ``"mesh"`` auto-detects the
    Tailnet IP when ``AITHER_MESH_OVERLAY_IP`` is not set.
    """
    from adk.mesh_discovery import detect_tailnet_overlay_ip

    mode = (reach_arg or "auto").strip().lower()
    if mode == "tunnel":
        return "tunnel", ""
    overlay_ip = detect_tailnet_overlay_ip()
    if mode == "mesh":
        return "mesh", overlay_ip
    if overlay_ip:
        return "mesh", overlay_ip
    return "tunnel", ""


def _resolve_up_bind_host(args: Any, *, reach: str = "tunnel", will_register: bool = False) -> str:
    """Resolve bind host for ``adk up``: loopback by default unless mesh/registered or explicit."""
    explicit = (getattr(args, "host", None) or "").strip()
    if explicit:
        return explicit
    env_host = os.environ.get("AITHER_HOST", "").strip()
    if env_host:
        return env_host
    if reach == "mesh" or will_register:
        return "0.0.0.0"  # noqa: S104
    return "127.0.0.1"


def cmd_up(args):
    """One command: run a persistent agent connected to your AitherOS fleet.

    Brings up ``aither-serve`` (single agent, identity ``aither`` by default),
    opens a secure Cloudflare quick-tunnel so the fleet can reach it, registers
    with the portal, and installs an autostart entry so it survives reboot.

    Two modes:
    - Interactive (a human at a terminal): minimal prompts, device-flow browser login.
    - Non-interactive (``--yes`` / not a TTY): ZERO prompts — everything from flags,
      env, and saved config; emits a machine-readable JSON status line. This is the
      path an autonomous agent uses to stand itself up unattended.

    By default the agent is DETACHED (the terminal is freed). ``--foreground`` blocks.
    Companions: ``adk status`` (state), ``adk down`` (stop + remove autostart).
    """
    import base64
    import getpass
    import re
    import secrets as _secrets
    import socket

    import httpx

    from adk import agent_daemon as daemon

    non_interactive = bool(getattr(args, "yes", False)) or not sys.stdin.isatty()
    offline = (os.environ.get("AITHER_OFFLINE", "").lower() in ("1", "true", "yes")
               or bool(getattr(args, "offline", False)))
    identity = getattr(args, "identity", None) or "aither"
    name = (getattr(args, "name", "") or "").strip() or re.sub(
        r"[^a-z0-9_-]", "-", f"{socket.gethostname()}-adk".lower())
    port = getattr(args, "port", None) or 8080
    foreground = bool(getattr(args, "foreground", False))
    persist = not getattr(args, "no_persist", False)
    force = bool(getattr(args, "force", False))
    dry_run = bool(getattr(args, "dry_run", False))
    require_register = bool(getattr(args, "require_register", False))
    provider = (getattr(args, "provider", "") or "").strip().lower()
    approval = getattr(args, "approve", None) or "file_write,shell_exec,shell"
    reach, mesh_overlay_ip = _resolve_up_reach(getattr(args, "reach", "") or "auto")
    will_register = not getattr(args, "no_register", False) and not offline
    no_room = bool(getattr(args, "no_room", False))
    # The brain pack the served agent loads. The server reads AGENT_BRAIN_PACK
    # first (adk.pack_discovery), so pin it explicitly: --brain-pack wins, else a
    # brain_pack.yaml in the cwd `adk up` was run from. Pinning (rather than
    # relying on the child inheriting the cwd) keeps the pack across the
    # reboot-autostart re-run, which starts in an arbitrary directory.
    brain_pack, _bp_err = _resolve_up_brain_pack(getattr(args, "brain_pack", "") or "")

    def _fail(code: int, error: str, hint: str = "", next_action: str = "") -> int:
        obj = {"ok": False, "error": error, "error_code": code}
        if hint:
            obj["hint"] = hint
        if next_action:
            obj["next_action"] = next_action
        if non_interactive:
            print(json.dumps(obj))
        else:
            print(f"  [x] {error}")
            if hint:
                print(f"      {hint}")
            if next_action:
                print(f"      -> {next_action}")
        return code

    if _bp_err:
        return _fail(2, _bp_err, "pass a brain_pack.yaml, or a directory that contains one",
                     next_action="fix --brain-pack, or omit it to use --identity alone")

    # ── Company persona: a login that belongs to a company runs as ITS agent ──
    # Only when nothing chose a persona already (no --identity, no --brain-pack,
    # no ./brain_pack.yaml, no AGENT_BRAIN_PACK) -- an explicit choice always
    # wins. --no-tenant-persona keeps the generic 'aither'. No synced company
    # pack (or no company login) leaves everything exactly as before.
    tenant_pack = ""
    if (not (getattr(args, "identity", None) or "").strip() and brain_pack is None
            and not os.environ.get("AGENT_BRAIN_PACK", "").strip()
            and not getattr(args, "no_tenant_persona", False)):
        _tp_path, _tp_ident, tenant_pack = _tenant_persona_pack(load_saved_config())
        if _tp_path:
            brain_pack, identity = _tp_path, _tp_ident
            if not non_interactive:
                print(f"  [i] Running as '{identity}' -- your company's pack '{tenant_pack}' "
                      "(--no-tenant-persona for the generic agent)")

    # ── Idempotency: already running? ──
    existing = daemon.read_status()
    if existing and daemon.pid_alive(existing.get("server_pid")):
        if force:
            daemon.kill_pid(existing.get("tunnel_pid"))
            daemon.kill_pid(existing.get("relay_pid"))
            daemon.kill_pid(existing.get("server_pid"))
            daemon.clear_status()
        else:
            existing["ok"] = True
            existing["already_running"] = True
            # The saved "autostart" is what an EARLIER run installed. An `adk down`
            # from another shell (or anything else) can have removed the entry since
            # while this agent kept running: check the OS, put a missing entry back,
            # and report what is there now -- never the remembered value.
            if persist and not dry_run:
                verified = daemon.ensure_autostart(_autostart_up_argv(
                    existing.get("identity") or identity, existing.get("port") or port,
                    provider, offline, brain_pack=str(brain_pack) if brain_pack else ""))
                _report_autostart(existing, verified)
                daemon.write_status({k: v for k, v in existing.items()
                                     if k not in ("ok", "already_running",
                                                  "autostart_reinstalled")})
                if not non_interactive:
                    print(_autostart_line(verified))
            if non_interactive:
                print(json.dumps(existing))
            else:
                print(f"  [+] Agent already running on :{existing.get('port')} "
                      f"(pid {existing.get('server_pid')}). "
                      "Use --force to restart, or 'adk down' to stop.")
            return 0
    if existing and force:
        # Give the server we just killed a moment to release its port, so the
        # owner probe below does not mistake our own dying daemon for a squatter.
        _deadline = time.time() + 10
        while daemon.port_owner(port) == "adk" and time.time() < _deadline:
            time.sleep(0.5)

    # :8080 is also where install-bonsai.sh / phone.sh put llama-server, and its
    # /health answered our poll — so `adk up` on such a box reported "healthy"
    # for a child that died on EADDRINUSE (2026-09-12). The same happens when
    # ANOTHER adk daemon holds the port (a WSL-side one behind wslrelay): it
    # passes the adk-body check, so the owner probe runs AFTER the idempotency
    # check above — any answer here is not ours. An explicit --port that is
    # taken is an error; otherwise step to the next free port and say so.
    port, _port_note, _port_err = _pick_up_port(
        daemon, port, explicit=bool(getattr(args, "port", None)))
    if _port_err:
        return _fail(3, _port_err, "Pick another --port, or stop the process holding it.")
    if _port_note and not non_interactive:
        print(f"  [i] {_port_note}")

    # ── Portal token (used for BOTH the hosted brain and registration) ──
    portal = (getattr(args, "portal", "") or _control_plane()).rstrip("/")
    saved = load_saved_config()
    portal_token = (getattr(args, "token", "") or os.environ.get("AITHER_PORTAL_TOKEN", "")
                    or saved.get("api_key", "") or saved.get("access_token", ""))

    def _device_login(client: str) -> str:
        login_url = _resolve_identity_url(
            getattr(args, "login_url", "") or os.environ.get("AITHER_PORTAL_URL", "")
            or portal or _DEFAULT_IDENTITY_URL)
        # `--github` federates GitHub's device flow (Identity mints the Aither
        # token from the GitHub identity); otherwise the standard Aither flow.
        use_github = bool(getattr(args, "github", False))
        print(f"  Signing in at {login_url} … ({'GitHub' if use_github else 'email'})")
        if use_github:
            dev = _github_device_flow_login(login_url, client_name=client)
        else:
            dev = _device_flow_login(login_url, client_name=client)
        tok = dev.get("access_token", "") or dev.get("token", "")
        if tok:
            try:
                save_saved_config({"api_key": tok})
            except (OSError, ValueError):
                pass
        return tok

    # ── Backend: local model  >  a provider key  >  the hosted Aither brain ──
    # The hosted-brain default means a normal human never needs an API key: if
    # there's no local model and no provider key, we sign in (device-flow) and
    # route inference through the gateway using the portal token.
    try:
        from adk.shell_launcher import _preflight_check
        have_backend, _backend_desc = _preflight_check()
    except (ImportError, RuntimeError, OSError):
        have_backend, _backend_desc = (False, "")

    use_gateway = False
    if not have_backend:
        cand = provider
        if not cand:
            _pk = _load_provider_keys()
            # Paid keys only; DeepSeek cloud is never auto-picked from a saved key
            # (owner 2026-11-12) -- pass --provider deepseek to use it.
            for p in ("openai", "anthropic"):
                if _pk.get(p) or os.environ.get(_KNOWN_PROVIDERS[p]["env"]):
                    cand = p
                    break
        if cand and cand not in _KNOWN_PROVIDERS:
            return _fail(2, f"unknown provider '{cand}'",
                         f"known: {', '.join(sorted(_KNOWN_PROVIDERS))}",
                         next_action="re-run with a supported --provider, or omit it")
        cand_key = ""
        if cand:
            cand_key = (_load_provider_keys().get(cand, "")
                        or os.environ.get(_KNOWN_PROVIDERS[cand]["env"], ""))

        if cand_key:
            provider = cand
            os.environ[_KNOWN_PROVIDERS[provider]["env"]] = cand_key
        elif provider:
            # Explicit --provider but no key for it.
            env_name = _KNOWN_PROVIDERS[provider]["env"]
            if non_interactive:
                return _fail(3, "no_backend",
                             f"provider '{provider}' selected but {env_name} is not set",
                             next_action=f"set {env_name}, or omit --provider to use the hosted brain")
            key = getpass.getpass(f"  {_KNOWN_PROVIDERS[provider]['label']} API key: ").strip()
            if not key:
                return _fail(3, "no_backend", "no key entered",
                             next_action="paste your API key, or omit --provider for the hosted brain")
            ok, msg = _test_provider_key(provider, key)
            print(f"  [{'+' if ok else 'x'}] {msg}")
            if not ok:
                return _fail(3, "invalid_key", "key failed validation (not saved)",
                             next_action="check the key and try again")
            _pk = _load_provider_keys()
            _pk[provider] = key
            _save_provider_keys(_pk)
            os.environ[env_name] = key
        else:
            # No local model + no provider key → default to the hosted Aither brain.
            if not portal_token and not offline:
                if non_interactive:
                    return _fail(3, "no_backend",
                                 "no local model, no API key, and not signed in",
                                 next_action="run 'adk login' (or set AITHER_PORTAL_TOKEN), "
                                             "or 'adk setup' for a local model")
                print("  No local model or API key found — using the hosted Aither brain "
                      "(no key needed).")
                try:
                    portal_token = _device_login(f"adk-up:{name}")
                except Exception as e:  # noqa: BLE001 — surface a clear next step
                    return _fail(3, f"sign-in failed: {e}", "",
                                 next_action="run 'adk login', pass --provider + key, "
                                             "or 'adk setup' for a local model")
            if portal_token:
                use_gateway = True
                provider = "gateway"
            else:
                return _fail(3, "no_backend",
                             "no local model and no hosted brain available",
                             next_action="run 'adk setup' for a local model, "
                                         "or drop --offline to use the hosted brain")

    # ── Portal token for REGISTRATION (reuse the one above, or acquire) ──
    if will_register and not portal_token:
        if non_interactive:
            if require_register:
                return _fail(5, "no_portal_token",
                             "unattended registration needs a token",
                             next_action="set AITHER_PORTAL_TOKEN or pass --token")
            will_register = False
        else:
            try:
                portal_token = _device_login(f"adk-up:{name}")
            except Exception as e:  # noqa: BLE001 — surface a clear next step
                return _fail(5, f"device-flow login failed: {e}", "",
                             next_action="pass --token, run 'adk login', or use --no-register")
            if not portal_token:
                will_register = False

    # ── cloudflared availability (auto-download if missing) ──
    # Skip cloudflared for mesh mode (no tunnel needed)
    cf = None
    if will_register and reach != "mesh":
        cf = _find_cloudflared()
        if not cf:
            if not non_interactive:
                print("  cloudflared not found — downloading it (one-time, ~50MB) …")
            cf = _ensure_cloudflared()
        if not cf:
            return _fail(4, "cloudflared_missing", _cloudflared_install_hint().strip(),
                         next_action="install cloudflared manually, or re-run with --no-register")

    # ── Callback bearer (the one secret the control plane presents back to us) ──
    auth_token = (getattr(args, "passphrase", "") or getattr(args, "auth_token", "")
                  or os.environ.get("AITHER_SERVER_API_KEY", ""))
    if not auth_token:
        auth_token = base64.urlsafe_b64encode(_secrets.token_bytes(24)).decode().rstrip("=")

    if dry_run:
        plan = {"ok": True, "dry_run": True, "identity": identity, "name": name,
                "port": port, "will_register": will_register, "offline": offline,
                "detached": not foreground, "persist": persist,
                "backend": "local" if have_backend else provider,
                "brain_pack": str(brain_pack) if brain_pack else None,
                "tenant_pack": tenant_pack or None}
        print(json.dumps(plan) if non_interactive else f"  [dry-run] {json.dumps(plan)}")
        return 0

    # ── Launch aither-serve (detached, logs to file) ──
    daemon._ensure_dirs()
    agent_log = daemon.LOG_DIR / "agent.log"
    tunnel_log = daemon.LOG_DIR / "tunnel.log"
    child_env = dict(os.environ)
    child_env["AITHER_SERVER_API_KEY"] = auth_token
    child_env["AITHER_TOOL_APPROVAL"] = approval or ""
    if brain_pack:
        child_env["AGENT_BRAIN_PACK"] = str(brain_pack)
    if offline:
        child_env["AITHER_OFFLINE"] = "1"
    no_register = bool(getattr(args, "no_register", False))
    bind_host = "0.0.0.0" if (reach == "mesh" and not no_register and not offline) else "127.0.0.1"
    child_env["AITHER_SERVE_HOST"] = bind_host
    if reach == "mesh" and not no_register and not offline and mesh_overlay_ip:
        child_env["AITHER_MESH_OVERLAY_IP"] = mesh_overlay_ip
    if sys.platform == "win32" and not non_interactive:
        try:
            import ctypes
            if ctypes.windll.shell32.IsUserAnAdmin():
                print("  [!] Warning: `adk up` is running in an elevated Administrator shell — "
                      "a non-elevated `adk down` will not be able to stop it.")
        except Exception:
            pass
    if use_gateway and portal_token:
        # Route inference through the hosted Aither brain with the portal token —
        # the router honours AITHER_LLM_BACKEND=gateway + AITHER_API_KEY (bearer).
        child_env["AITHER_API_KEY"] = portal_token
        child_env["AITHER_LLM_BACKEND"] = "gateway"
        _eps = _derive_cloud_endpoints(_resolve_identity_url(
            getattr(args, "login_url", "") or os.environ.get("AITHER_PORTAL_URL", "")
            or portal or _DEFAULT_IDENTITY_URL))
        if _eps and _eps.get("inference_url"):
            child_env["AITHER_INFERENCE_URL"] = _eps["inference_url"]
    serve_argv = [sys.executable, "-m", "adk.server",
                  "--host", bind_host, "--port", str(port), "--identity", identity]
    if provider and provider != "gateway":
        serve_argv += ["--backend", provider]
    if not non_interactive:
        _brain = "hosted Aither brain" if use_gateway else (provider or "local")
        print(f"  Starting agent ({_brain}, http://{bind_host}:{port}) …")
    spawned_at = time.time()
    server_pid = daemon.spawn_detached(serve_argv, agent_log, env=child_env)

    # pid + not_before: only OUR child counts as healthy. A foreign daemon that
    # grabbed the port first answers /health with an older started_at, and a
    # child that lost the bind exits — both fail here instead of "healthy".
    # A first start on a new computer is slow: the server compiles its modules, then makes
    # a run of cloud calls before it answers (measured 2026-11-16, clean Windows Sandbox,
    # cloud reachable: ~105 s; the old 60 s limit killed it, so `adk up` failed on first
    # use and again at every logon). ADK_UP_HEALTH_TIMEOUT overrides the 240 s default.
    health_wait = _up_health_timeout()
    if not daemon.wait_for_health(port, timeout=health_wait, pid=server_pid,
                                  not_before=spawned_at):
        daemon.kill_pid(server_pid)
        return _fail(1, f"agent did not become healthy on :{port} in {health_wait:g}s "
                        "(or another server answered that port)",
                     f"see {agent_log}")
    if not non_interactive:
        print(f"  [+] Agent healthy on :{port}")

    # ── Tunnel + register ──
    public_url = None
    tunnel_pid = None
    registered = False
    if reach == "mesh":
        # Mesh mode: use overlay IP, no tunnel
        mesh_overlay_ip = mesh_overlay_ip or os.environ.get("AITHER_MESH_OVERLAY_IP", "").strip()
        if will_register and not mesh_overlay_ip:
            return _fail(2, "mesh_mode_no_overlay_ip",
                        "reach='mesh' requires AITHER_MESH_OVERLAY_IP to be set")
        if mesh_overlay_ip and will_register:
            if not non_interactive:
                print(f"  [+] Mesh mode: overlay IP {mesh_overlay_ip}")
            reg = (getattr(args, "register_url", "")
                   or f"{portal}/api/genesis/v1/agent/fleet/register")
            public_url = f"http://{mesh_overlay_ip}:{port}"
            from adk.a2a_identity import get_a2a_public_key
            public_key = get_a2a_public_key()
            body = {"name": name, "invoke_url": public_url, "reach": "mesh",
                    "agent_type": "adk-agent", "token": auth_token,
                    "model": getattr(args, "model", None) or "", "provider_hint": provider,
                    "public_key": public_key}
            hdrs = {"Content-Type": "application/json"}
            if portal_token:
                hdrs["Authorization"] = f"Bearer {portal_token}"
            try:
                rr = httpx.post(reg, json=body, headers=hdrs, timeout=20)
                registered = rr.status_code < 300
                if not registered:
                    if require_register:
                        daemon.kill_pid(server_pid)
                        return _fail(5, f"registration rejected ({rr.status_code})",
                                     rr.text[:200])
                    if not non_interactive:
                        print(f"  [!] Registration returned {rr.status_code} — "
                              "agent is up locally; heartbeat will retry.")
            except (httpx.HTTPError, OSError) as e:
                if require_register:
                    daemon.kill_pid(server_pid)
                    return _fail(5, f"registration failed: {e}")
                if not non_interactive:
                    print(f"  [!] Registration failed ({e}) — heartbeat will retry.")
    elif will_register and cf:
        tunnel_pid = daemon.spawn_detached(
            [cf, "tunnel", "--url", f"http://localhost:{port}", "--no-autoupdate"],
            tunnel_log)
        public_url = daemon.tail_for_pattern(
            tunnel_log, r"https://[a-z0-9-]+\.trycloudflare\.com", timeout=45)
        if not public_url:
            daemon.kill_pid(tunnel_pid)
            tunnel_pid = None
            if require_register:
                daemon.kill_pid(server_pid)
                return _fail(4, "tunnel_failed", f"no trycloudflare URL; see {tunnel_log}")
            if not non_interactive:
                print("  [!] Tunnel did not come up — running local-only (will retry via heartbeat).")
        else:
            if not non_interactive:
                print(f"  [+] Tunnel live: {public_url}")
            reg = (getattr(args, "register_url", "")
                   or f"{portal}/api/genesis/v1/agent/fleet/register")
            from adk.a2a_identity import get_a2a_public_key
            public_key = get_a2a_public_key()
            body = {"name": name, "invoke_url": public_url, "reach": "tunnel",
                    "agent_type": "adk-agent", "token": auth_token,
                    "model": getattr(args, "model", None) or "", "provider_hint": provider,
                    "public_key": public_key}
            hdrs = {"Content-Type": "application/json"}
            if portal_token:
                hdrs["Authorization"] = f"Bearer {portal_token}"
            try:
                rr = httpx.post(reg, json=body, headers=hdrs, timeout=20)
                registered = rr.status_code < 300
                if not registered:
                    if require_register:
                        daemon.kill_pid(tunnel_pid)
                        daemon.kill_pid(server_pid)
                        return _fail(5, f"registration rejected ({rr.status_code})",
                                     rr.text[:200])
                    if not non_interactive:
                        print(f"  [!] Registration returned {rr.status_code} — "
                              "agent is up locally; heartbeat will retry.")
            except (httpx.HTTPError, OSError) as e:
                if require_register:
                    daemon.kill_pid(tunnel_pid)
                    daemon.kill_pid(server_pid)
                    return _fail(5, f"registration failed: {e}")
                if not non_interactive:
                    print(f"  [!] Registration failed ({e}) — heartbeat will retry.")

    # ── Company room (a login that belongs to a company joins ITS room) ──
    # Offline and --no-register are both "nothing leaves this box"; --no-room is
    # the explicit opt-out. Never fatal: the room is extra, the agent is the point.
    room_status: dict = {"room": None, "room_note": "", "relay_pid": None}
    if no_room:
        room_status["room_note"] = "--no-room" if _login_company_tenant(saved) else ""
    elif not offline and not getattr(args, "no_register", False):
        room_status = _up_join_company_room(
            daemon, saved, identity, _relay_credential(None, saved) or portal_token)
    if not non_interactive and _room_line(room_status):
        print(_room_line(room_status))

    # ── Persist (autostart) ──
    autostart = None
    if persist:
        up_argv = _autostart_up_argv(identity, port, provider, offline,
                                     brain_pack=str(brain_pack) if brain_pack else "",
                                     no_room=no_room)
        # Install (rewriting the wrapper: the port or identity may have changed),
        # then record what the OS reports -- not what the installer returned.
        _verified = daemon.ensure_autostart(up_argv, refresh=True)
        autostart = _verified.get("entry")
        if _verified.get("state") != "present" and not non_interactive:
            print(_autostart_line(_verified))

    # ── Status file (single source of truth for status/down) ──
    # The agent serves its own streaming chat page at "/" — that's where a human
    # actually talks to it (live tokens, no 30s blank wait), reachable locally.
    chat_url = f"http://127.0.0.1:{port}/"
    status = {
        "ok": True, "identity": identity, "name": name, "port": port,
        "server_pid": server_pid, "tunnel_pid": tunnel_pid,
        "invoke_url": public_url, "registered": registered,
        "offline": offline, "detached": not foreground,
        "backend": "local" if have_backend else provider,
        "autostart": autostart, "portal": portal, "chat_url": chat_url,
        "log_path": str(agent_log),
        "spawned_at": spawned_at,
        "room": room_status.get("room"), "room_nick": room_status.get("room_nick"),
        "room_note": room_status.get("room_note") or None,
        "relay_pid": room_status.get("relay_pid"),
    }
    daemon.write_status(status)

    # ── Email the access link (optional) ──
    email_to = getattr(args, "email", "") or saved.get("notify_email", "")
    if email_to and public_url:
        _email_tunnel_link(email_to, name, f"{public_url.rstrip('/')}/#k={auth_token}",
                           public_url, quiet=non_interactive)

    # ── Report ──
    if non_interactive:
        print(json.dumps({**status, "health": "healthy"}))
    else:
        print()
        print("  [OK] Your agent is running.")
        if public_url:
            print(f"     Fleet: {portal}/portal/fleet")
            print(f"     URL:   {public_url}")
            print(_render_phone_access(public_url, auth_token))
        print(f"     Chat:  {chat_url}")
        print(f"     Logs:  {agent_log}")
        print("     Stop:  adk down     Status: adk status")
        # Open the chat page so a non-technical user has somewhere to talk to it.
        # Interactive + detached only (never in --yes or blocking --foreground).
        if not foreground:
            try:
                import webbrowser
                # Pass the callback bearer in the URL fragment (#k=…) — the browser
                # never sends it to the server or logs, so the chat page can call the
                # gated /chat/stream without the user pasting a token.
                webbrowser.open(f"{chat_url}#k={auth_token}")
            except Exception:  # noqa: BLE001 — opening a browser is best-effort
                pass

    if foreground:
        if not non_interactive:
            print("\n  Foreground mode — Ctrl+C to stop.")
        try:
            while daemon.pid_alive(server_pid):
                time.sleep(2)
        except KeyboardInterrupt:
            print("\n  Stopping …")
            daemon.kill_pid(tunnel_pid)
            daemon.kill_pid(server_pid)
            daemon.clear_status()
    return 0


def _pick_up_port(daemon, port: int, explicit: bool) -> tuple[int, str, str]:
    """Choose the port `adk up` binds: (port, note, error).

    Any answer on the port counts as taken — a llama-server ('other') or an adk
    daemon that is not ours ('adk'; ours was already handled by the caller's
    idempotency check). An explicit --port that is taken is an error; the
    default steps to the next free port within 20 and notes it.
    """
    owner = daemon.port_owner(port)
    if owner is None:
        return port, "", ""
    what = "another adk agent" if owner == "adk" else "another server (your local Bonsai?)"
    if explicit:
        return port, "", f":{port} is already served by {what}."
    for cand in range(port + 1, port + 20):
        if daemon.port_owner(cand) is None:
            return cand, f":{port} is in use by {what}; starting the agent on :{cand} instead", ""
    return port, "", f":{port} is in use by {what} and no free port in :{port + 1}-:{port + 19}."


#: Persona files a synced company pack may carry, in preference order. The
#: platform's company packs ship their app config as packs/<id>/app_pack.yaml; a
#: pack built by `adk pack new` ships brain_pack.yaml. Both carry system_prompt.
_TENANT_PERSONA_FILES = ("brain_pack.yaml", "app_pack.yaml")


def _tenant_persona_pack(
        saved: dict, packs_root: Path | None = None) -> tuple[Path | None, str, str]:
    """(persona yaml, identity, pack_id) of the login's COMPANY pack, or (None, "", "").

    An employee's laptop should run as THEIR company's agent (the company's
    own persona), not the generic 'aither'. The pack sync records why each pack is
    on this device (``.aither-entitlement.json``); only a pack the portal listed
    as ``source: tenant`` for THIS login's tenant counts -- a bought pack never
    hijacks the persona, and another tenant's leftover pack on a shared machine
    is ignored. The tenant is the saved login's; it only CHOOSES among packs the
    portal already entitled to that login, it grants nothing.
    """
    tenant = _login_company_tenant(saved)
    if not tenant:
        return None, "", ""
    root = packs_root or (Path.home() / ".aitheros" / "packs")
    try:
        candidates = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return None, "", ""
    try:
        import yaml
    except ImportError:
        return None, "", ""
    for pack_dir in candidates:
        try:
            rec = json.loads((pack_dir / ".aither-entitlement.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (not isinstance(rec, dict) or rec.get("source") != "tenant"
                or rec.get("tenant_id") != tenant):
            continue
        for fname in _TENANT_PERSONA_FILES:
            for persona in sorted(pack_dir.rglob(fname)):
                try:
                    data = yaml.safe_load(persona.read_text(encoding="utf-8")) or {}
                except (OSError, yaml.YAMLError):
                    continue
                if not isinstance(data, dict) or not str(data.get("system_prompt") or "").strip():
                    continue
                raw_id = str(data.get("identity") or data.get("id") or pack_dir.name)
                ident = re.sub(r"[^a-z0-9_-]", "-", raw_id.strip().lower()).strip("-")
                if ident:
                    return persona.resolve(), ident, pack_dir.name
    return None, "", ""


def _resolve_up_brain_pack(raw: str) -> tuple[Path | None, str]:
    """(absolute brain_pack.yaml, error) for ``adk up``.

    ``raw`` is the ``--brain-pack`` value: a brain_pack.yaml, or a directory that
    holds one. Empty ``raw`` falls back to ``./brain_pack.yaml`` when present
    (the documented "run adk up from the pack dir" path) unless
    ``AGENT_BRAIN_PACK`` is already set, which the server honours on its own.
    An explicit value that does not resolve is an error, never a silent default.
    """
    raw = (raw or "").strip()
    if not raw:
        if os.environ.get("AGENT_BRAIN_PACK", "").strip():
            return None, ""
        cwd_pack = Path.cwd() / "brain_pack.yaml"
        return (cwd_pack.resolve(), "") if cwd_pack.is_file() else (None, "")
    p = Path(raw).expanduser()
    if p.is_dir():
        p = p / "brain_pack.yaml"
    if not p.is_file():
        return None, f"brain pack not found: {raw}"
    return p.resolve(), ""


def _report_autostart(status: dict, verified: dict) -> None:
    """Put the VERIFIED autostart state into a status dict (in place)."""
    status["autostart"] = verified.get("entry")
    status["autostart_state"] = verified.get("state")
    if verified.get("reinstalled"):
        status["autostart_reinstalled"] = True
    if verified.get("owner"):
        status["autostart_owner"] = verified["owner"]
    else:
        status.pop("autostart_owner", None)


def _autostart_line(verified: dict) -> str:
    """One line for a person: what the logon entry is right now."""
    state = verified.get("state")
    if state == "present":
        return (f"  [+] Autostart: {verified.get('entry')}"
                + (" (was missing -- reinstalled)" if verified.get("reinstalled") else ""))
    if state == "other-home":
        return (f"  [!] Autostart: MISSING for this agent home -- the logon entry belongs to "
                f"another home ({verified.get('owner')}) and was left alone.")
    return ("  [!] Autostart: MISSING -- the agent will not start at logon. Run `adk up` "
            "(elevated if the scheduled task is refused) to reinstall it.")


def _autostart_up_argv(identity: str, port: int, provider: str, offline: bool,
                       brain_pack: str = "", no_room: bool = False) -> list[str]:
    """Build the command the autostart entry re-runs at logon (unattended, detached)."""
    argv = [sys.executable, "-m", "adk.cli", "up",
            "--identity", identity, "--port", str(port), "--yes"]
    if brain_pack:
        argv += ["--brain-pack", brain_pack]
    # 'gateway' is the hosted-brain sentinel, not a real --provider — at reboot the
    # saved portal token is re-resolved and the hosted brain is chosen again.
    if provider and provider != "gateway":
        argv += ["--provider", provider]
    if offline:
        argv += ["--offline"]
    if no_room:
        # An opt-out that the logon re-run forgot would rejoin the room at reboot.
        argv += ["--no-room"]
    return argv


def cmd_sandbox(args) -> int:
    """Self-host AitherSandbox and link it to your portal (optional safe-testing).

    ``adk sandbox up`` deploys the aitheros-sandbox service container on THIS
    machine, opens a Cloudflare quick-tunnel, and registers the sandbox with the
    portal so aitherium.com can route "try it in your sandbox" to you. ``adk
    sandbox down`` stops it; ``adk sandbox status`` shows the linked URL.

    The sandbox is OPTIONAL and self-hosted by design — this machine keeps all
    test/eval execution local; only the linked tunnel URL reaches the portal.
    """
    action = getattr(args, "sandbox_action", "status")
    if action == "up":
        return _cmd_sandbox_up(args)
    if action == "down":
        return _cmd_sandbox_down(args)
    return _cmd_sandbox_status(args)


def _sandbox_status_path() -> str:
    return os.path.join(os.path.expanduser("~/.aither"), "adk-sandbox.json")


def _cmd_sandbox_status(args) -> int:
    import json as _json
    import subprocess as _sp
    st = {}
    try:
        with open(_sandbox_status_path(), encoding="utf-8") as f:
            st = _json.load(f)
    except Exception:
        pass
    if not st:
        print("  [·] AitherSandbox is not deployed on this machine — 'adk sandbox up' to deploy")
        return 0
    try:
        r = _sp.run(["docker", "inspect", "-f", "{{.State.Running}}", "aitheros-sandbox"],
                    capture_output=True, text=True, timeout=15)
        running = r.stdout.strip() == "true"
    except Exception:
        running = False
    print(f"  [+] AitherSandbox: {'running' if running else 'stopped'}")
    print(f"      local:  http://localhost:{st.get('port', 8131)}")
    print(f"      public: {st.get('public_url') or '(none — tunnel down)'}")
    print(f"      portal: {'registered' if st.get('registered') else 'not registered'}")
    return 0


def _cmd_sandbox_up(args) -> int:
    import json as _json
    import socket
    import subprocess as _sp
    import time as _time

    import httpx

    from adk import agent_daemon as daemon

    non_interactive = bool(getattr(args, "yes", False)) or not sys.stdin.isatty()
    offline = os.environ.get("AITHER_OFFLINE", "").lower() in ("1", "true", "yes")
    port = getattr(args, "port", None) or 8131
    image = os.environ.get("AITHER_SANDBOX_IMAGE", "aitheros-sandbox:latest")
    portal = getattr(args, "portal", _control_plane())
    # DS8: Read portal token from ~/.aither/ (device-flow login), then env, then CLI arg
    _aither_dir = Path(os.path.expanduser("~/.aither"))
    _portal_token_file = _aither_dir / "portal-token"
    portal_token = (
        getattr(args, "token", "")
        or os.environ.get("AITHER_PORTAL_TOKEN", "")
        or (_portal_token_file.read_text().strip() if _portal_token_file.exists() else "")
    )
    name = (getattr(args, "name", "") or "").strip() or re.sub(
        r"[^a-z0-9_-]", "-", f"{socket.gethostname()}-sandbox".lower())

    def _out(code: int, obj: dict) -> int:
        if non_interactive:
            print(json.dumps(obj))
        return code

    # 1) Deploy the sandbox container (idempotent: remove + recreate).
    try:
        _sp.run(["docker", "rm", "-f", "aitheros-sandbox"], capture_output=True, text=True, timeout=20)
    except Exception:
        pass
    # BYOK env for the stranger's own provider (P5006). Built as `-e NAME=value`
    # rather than baked into the image or passed as argv: argv is visible in
    # `docker inspect` and in `ps` on the host, and a key that leaks there leaks
    # to every process on the box. Nothing is printed -- the summary below says
    # which backend, never the key.
    backend = (getattr(args, "backend", "") or "").strip()
    base_url = (getattr(args, "base_url", "") or "").strip()
    key_names = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY",
                 "deepseek": "DEEPSEEK_API_KEY"}
    env_args: list = []
    if backend:
        env_args += ["-e", f"AITHER_LLM_BACKEND={backend}"]
        key_name = key_names.get(backend, "")
        api_key = (getattr(args, "api_key", "") or "").strip() or (
            os.environ.get(key_name, "") if key_name else "")
        if key_name and api_key:
            env_args += ["-e", f"{key_name}={api_key}"]
        elif key_name:
            print(f"  ! no {key_name} in the environment and no --api-key: the sandbox "
                  f"will start, and {backend} calls from it will fail with no key")
    if base_url:
        env_args += ["-e", f"AITHER_LLM_BASE_URL={base_url}",
                     "-e", f"OPENAI_BASE_URL={base_url}"]
    try:
        r = _sp.run(
            ["docker", "run", "-d", "--name", "aitheros-sandbox",
             "--restart", "unless-stopped", "-p", f"{port}:8131", *env_args, image],
            capture_output=True, text=True, timeout=300,
        )
    except FileNotFoundError:
        return _out(4, {"ok": False, "error": "docker_missing",
                        "hint": "AitherSandbox self-hosting needs Docker on this machine"})
    if r.returncode != 0:
        return _out(4, {"ok": False, "error": "docker run failed",
                        "detail": r.stderr.strip()[:400],
                        "hint": "set AITHER_SANDBOX_IMAGE to a published aitheros-sandbox image"})

    # 2) Tunnel (skip for offline / --no-register).
    public_url = None
    tunnel_pid = None
    if not offline and not getattr(args, "no_register", False):
        cf = _find_cloudflared() or _ensure_cloudflared()
        if cf:
            tunnel_log = os.path.join(os.path.expanduser("~/.aither"), "adk-sandbox-tunnel.log")
            tunnel_pid = daemon.spawn_detached(
                [cf, "tunnel", "--url", f"http://localhost:{port}", "--no-autoupdate"], tunnel_log)
            public_url = daemon.tail_for_pattern(
                tunnel_log, r"https://[a-z0-9-]+\.trycloudflare\.com", timeout=45)

    # 3) Register the sandbox with the portal.
    registered = False
    if public_url and not offline:
        try:
            body = {"name": name, "invoke_url": public_url, "reach": "tunnel",
                    "agent_type": "sandbox", "token": portal_token, "port": port}
            hdrs = {"Content-Type": "application/json"}
            if portal_token:
                hdrs["Authorization"] = f"Bearer {portal_token}"
            rr = httpx.post(f"{portal}/api/genesis/v1/agent/fleet/register",
                            json=body, headers=hdrs, timeout=20)
            if rr.status_code < 300:
                registered = True
            elif rr.status_code in (401, 403):
                # DS8: Distinguish auth errors from transport errors
                if rr.status_code == 401:
                    print("portal: authorization failed (401) — check AITHER_PORTAL_TOKEN "
                          "or run 'adk login'")
                else:
                    print("portal: access denied (403) — check your permissions")
                registered = False
        except (httpx.HTTPError, OSError) as _e:
            print(f"portal: NOT registered (transport error: {type(_e).__name__}) — "
                     f"sandbox is local-only")
            registered = False

    try:
        with open(_sandbox_status_path(), "w", encoding="utf-8") as f:
            _json.dump({"port": port, "public_url": public_url, "registered": registered,
                        "tunnel_pid": tunnel_pid, "updated": _time.time()}, f)
    except Exception:
        pass

    obj = {"ok": True, "port": port, "local_url": f"http://localhost:{port}",
           "public_url": public_url, "registered": registered}
    if non_interactive:
        print(json.dumps(obj))
    else:
        print(f"  [+] AitherSandbox up on :{port}")
        print(f"      local:  http://localhost:{port}")
        if public_url:
            print(f"      public: {public_url}")
        if registered:
            print("      portal: registered — aitherium.com can route try-it-in-sandbox to you")
        else:
            print("      portal: NOT registered (tunnel/portal unreachable) — sandbox is local-only")
    return 0


def _cmd_sandbox_down(args) -> int:
    import json as _json
    import subprocess as _sp
    try:
        _sp.run(["docker", "rm", "-f", "aitheros-sandbox"], capture_output=True, text=True, timeout=60)
    except Exception:
        pass
    try:
        with open(_sandbox_status_path(), encoding="utf-8") as f:
            st = _json.load(f)
        if st.get("tunnel_pid"):
            from adk import agent_daemon as daemon
            daemon.kill_pid(st["tunnel_pid"])
    except Exception:
        pass
    try:
        os.remove(_sandbox_status_path())
    except Exception:
        pass
    print("  [x] AitherSandbox stopped (container removed, tunnel closed)")
    return 0


# What `adk bonsai-local` can run, keyed by catalog id. The two 27B generations are each a
# baked image: the PrismML llama.cpp fork plus the GGUF. Bonsai 2 needs a fork build at
# or after prism-b10685-7dffb15 (PTQ1_0 + the shared Walsh-Hadamard transform, PRs #148
# and #150); a STOCK llama.cpp, or the previous generation's baked image, loads the
# Bonsai 2 file and emits gibberish, which is why the image name carries the generation.
BONSAI_LOCAL_MODELS: dict[str, dict[str, str]] = {
    "bonsai2-27b": {
        "image": "aither-llamacpp-bonsai2:latest",
        "label": "Bonsai 2 27B",
        "weights": "Ternary-Bonsai-2-27B-PQ2_0.gguf on CUDA, PTQ1_0 (5.9 GB) on CPU",
        "release": "prism-b10685-7dffb15",
    },
    "bonsai-27b": {
        "image": "aither-llamacpp-bonsai:latest",
        "label": "Bonsai-27B (previous generation)",
        "weights": "Bonsai-27B-Q1_0.gguf (3.8 GB)",
        "release": "prism-b9596-9fcaed7 or newer",
    },
    # A sparse MoE, not a Bonsai: 8B total, about 1B active per token. The weights are the
    # model author's own GGUF and are NOT baked: they download once to ~/.aither/models
    # and are mounted read-only. It needs no fork: mainline llama.cpp has carried the
    # `bailingmoe3` architecture since 2026-08-17, so the image is the PUBLIC mainline
    # server image, pinned by digest (build 11312). This tier is CPU-only for now: that
    # image has no CUDA, and a GPU run has not been measured. Measured 2026-10-01 on this
    # digest, 8 threads: /health in ~34 s, 35 tok/s decode, 3.9 GB resident (#10547).
    # It is the CPU fallback, NOT a replacement for Bonsai: on the held-out set
    # (`eval_model.py`, 32 items, same day) it scored 0.74 against Bonsai 2 27B's 0.96
    # (routing 0.71 vs 0.96, format 0.68 vs 1.00). A box with a GPU should run Bonsai.
    "ling-tiny-8b": {
        "image": "ghcr.io/ggml-org/llama.cpp@sha256:"
                 "23fd59bc5e5b06ca68003a5772d441f0411fb723eeaff850b9111bcd2ac4fd33",
        "label": "Ling-3.0-tiny 8B-A1B (sparse MoE, CPU)",
        "weights": "Ling-3.0-tiny-Q4_K_M.gguf (4.8 GB, downloaded once, mounted)",
        "release": "mainline llama.cpp b11312",
        "gguf_file": "Ling-3.0-tiny-Q4_K_M.gguf",
        "gguf_url": "https://huggingface.co/inclusionAI/Ling-3.0-tiny-GGUF/resolve/main/"
                    "Ling-3.0-tiny-Q4_K_M.gguf",
        "gguf_sha256": "246d67d45f5b0c7447ca0ce0bdb8b46b8a47b593c5068635dc16422c051d7be9",
        "gguf_bytes": "4823894944",
    },
}


#: `--model` choices: the native sizes (adk.bonsai_native.BONSAI_SIZES) plus the
#: container-only entries above. "" = --auto (native) / bonsai2-27b (--container).
BONSAI_LOCAL_MODEL_CHOICES = ("", "bonsai-1.7b", "bonsai-4b", "bonsai-8b", "bonsai-27b",
                              "bonsai2-2b", "bonsai2-4b", "bonsai2-9b", "bonsai2-27b",
                              "ling-tiny-8b")


def _bonsai_local_gguf_path(spec: dict[str, str]) -> str:
    """Where a mounted (not baked) model's GGUF lives on this machine."""
    override = os.environ.get("AITHER_BONSAI_GGUF", "")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.expanduser("~/.aither"), "models", spec["gguf_file"])


def _bonsai_local_gguf_present(spec: dict[str, str], path: str) -> bool:
    """True when the file is there at the catalogued size.

    Size only: the sha256 is checked once, at download, because re-hashing several GB on
    every start costs more than it protects. A same-size file swapped in afterwards is
    therefore NOT detected here."""
    try:
        return os.path.isfile(path) and os.path.getsize(path) == int(spec.get("gguf_bytes", ""))
    except (OSError, ValueError):
        return False


def _bonsai_local_fetch_gguf(spec: dict[str, str], path: str) -> bool:
    """Download the GGUF to `path`, verifying size and sha256 before it gets its real name.

    A download that fails either check is deleted and False is returned: a truncated or
    substituted download must never be served as if it were the catalogued file. The
    partial file is removed on every exit, including Ctrl-C."""
    import hashlib
    import http.client
    import urllib.request

    def _drop(p: str) -> None:
        try:
            os.remove(p)
        except FileNotFoundError:
            return
        except OSError as e:
            print(f"  [!] Could not remove {p} ({e}); delete it by hand.")

    if not (spec.get("gguf_url") and spec.get("gguf_sha256")
            and str(spec.get("gguf_bytes", "")).isdigit()):
        print("  [!] This model's catalogue entry has no pinned url/size/sha256; refusing "
              "to download an unverifiable file.")
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    part = path + ".part"
    digest = hashlib.sha256()
    total = 0
    req = urllib.request.Request(spec["gguf_url"], headers={"User-Agent": "awdk-bonsai-local"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as out:
            while True:
                chunk = r.read(1 << 22)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                total += len(chunk)
    except (OSError, http.client.HTTPException) as e:
        print(f"  [!] Download failed ({type(e).__name__}: {e}).")
        _drop(part)
        return False
    except BaseException:  # Ctrl-C and friends: do not leave several GB behind
        _drop(part)
        raise
    if total != int(spec["gguf_bytes"]) or digest.hexdigest() != spec["gguf_sha256"]:
        print(f"  [!] {spec['gguf_file']} does not match the catalogued size/sha256 "
              f"(got {total} bytes); deleted it. Nothing was started.")
        _drop(part)
        return False
    try:
        os.replace(part, path)
    except OSError as e:
        print(f"  [!] Could not move the verified download into place ({e}).")
        _drop(part)
        return False
    return True


def _bonsai_local_save_backend(port: int, model: str) -> None:
    """Make bonsai-local THE configured backend, so `adk start`, `adk up`, the SDK and
    awsh use it without a flag. The old hint, `adk --backend bonsai-local`, was not a
    real flag (2026-09-12)."""
    try:
        save_saved_config({
            "default_backend": "bonsai-local",
            "inference_url": f"http://127.0.0.1:{port}/v1",
            "default_model": model,
        })
        print(f"  [+] Configured as your backend: bonsai-local http://127.0.0.1:{port}/v1")
        print("      adk status / adk start / awsh now use it. Undo: adk backend set gateway")
    except Exception as e:  # noqa: BLE001 — the server is up either way
        print(f"  [!] Could not save backend config ({e}); run: "
              f"adk backend set bonsai-local --base-url http://127.0.0.1:{port}/v1")


def _bonsai_local_print_status(report: dict) -> None:
    hw = report["hardware"]
    print(f"  This computer: {hw['os']}/{hw['arch']}, {hw['kind']} ({hw['gpu']}), "
          f"GPU memory {hw['vram_gb']} GB, RAM {hw['ram_gb']} GB")
    for row in report["sizes"]:
        mark = "*" if row["id"] == report["recommended"] else " "
        where = row["placement"].upper() if row["fits"] else "does not fit"
        print(f"  {mark} {row['id']:<12} {row['quant']:<7} "
              f"{row['disk_bytes'] / 1e9:5.2f} GB  {where:<13} {row['reason']}")
    print("  * = what --auto picks")
    if report["installed"]:
        state = "running" if report["running"] else "NOT running"
        print(f"  Installed: {report['model']} ({report['quant']}, {report['placement']}) "
              f"-- {state} on {report['endpoint']}")
    else:
        print("  Installed: nothing yet. Run: adk bonsai-local --auto")


def cmd_bonsai_local(args) -> int:
    """`adk bonsai-local`: every Bonsai size, natively (default) or in a container.

    Native (adk.bonsai_native): the pinned PrismML llama.cpp fork + the chosen GGUF from
    weights.aitherium.com, sha256-checked, autostarted at sign-in, smoke-tested with a
    chat answer AND a tool call. `--container` keeps the Docker path
    (_cmd_bonsai_local_container).
    """
    import json as _json

    if getattr(args, "container", False):
        return _cmd_bonsai_local_container(args)
    from adk import bonsai_native as bn

    as_json = getattr(args, "json", False)
    if getattr(args, "status", False):
        report = bn.status_report()
        if as_json:
            print(_json.dumps(report))
        else:
            _bonsai_local_print_status(report)
        return 0
    if getattr(args, "remove", False):
        had = bn.remove(purge=getattr(args, "purge", False))
        if as_json:
            print(_json.dumps({"ok": True, "removed": had}))
        else:
            print("  [+] Local model removed." if had else "  [=] Nothing was installed.")
        return 0
    if getattr(args, "stop", False):
        autostarts = bool((bn.read_state() or {}).get("autostart"))
        stopped = bn.stop()
        if as_json:
            print(_json.dumps({"ok": True, "stopped": stopped}))
        elif stopped:
            print("  [+] Stopped." + (" It starts again at your next sign-in "
                                      "(adk bonsai-local --remove stops that)."
                                      if autostarts else ""))
        else:
            print("  [=] No native bonsai-local is installed (a container: add --container).")
        return 0

    model = getattr(args, "model", "") or ""
    if model and model not in bn.BONSAI_SIZES:
        print(f"  [!] {model} runs in a container only; add --container.")
        return 1
    port = int(getattr(args, "port", 0) or BONSAI_LOCAL_PORT)
    outcome = bn.install(
        model=model, auto=getattr(args, "auto", False) or not model, port=port,
        backend=getattr(args, "backend", "") or "", quant=getattr(args, "quant", "") or "",
        autostart=not getattr(args, "no_autostart", False),
        smoke=not getattr(args, "no_smoke", False),
        dry_run=getattr(args, "dry_run", False))
    if as_json:
        print(_json.dumps({"ok": outcome.ok, "model": outcome.model, "port": outcome.port,
                           "error": outcome.error, "smoke": outcome.smoke}))
    if not outcome.ok:
        if not as_json:
            print(f"  [!] {outcome.error}")
        return 1
    if getattr(args, "dry_run", False):
        return 0
    when = ("it starts by itself when you sign in" if not getattr(args, "no_autostart", False)
            else "started for this session only (--no-autostart)")
    print(f"  [+] {outcome.model} live on http://127.0.0.1:{port}/v1 (model name "
          f"{bn.SERVED_NAME}); {when}.")
    if not getattr(args, "no_configure", False):
        _bonsai_local_save_backend(port, outcome.model)
    return 0


def _cmd_bonsai_local_container(args) -> int:
    """`adk bonsai-local --container`: Bonsai 2 27B in a container on :8090.

    NOT the `local` preset: that one targets AitherVLLMSwap on :8201, a fleet service.
    This docstring used to claim otherwise, which is why the pairing looked wired.

    Runs a baked PrismML llama.cpp fork image (default aither-llamacpp-bonsai2:latest,
    `--model bonsai-27b` for the previous generation's image; see BONSAI_LOCAL_MODELS) —
    llama-server on the ternary GGUF — mapped to host :8090, so the Living OS at
    aitherium.com detects it (localhost:8090/health) and chats on YOUR hardware.
    GPU is used automatically when present (the image requests -ngl 99); on a CPU-only
    box llama.cpp falls back to CPU (AVX). No GPU required to run — just slower.

    Serves OpenAI-compat: GET /health, POST /v1/chat/completions, POST /completion.
    """
    import shlex
    import shutil
    import subprocess

    model = getattr(args, "model", "") or os.environ.get("AITHER_BONSAI_MODEL", "bonsai2-27b")
    spec = BONSAI_LOCAL_MODELS.get(model)
    if spec is None and model in ("bonsai-1.7b", "bonsai-4b", "bonsai-8b", "bonsai2-2b",
                                  "bonsai2-4b", "bonsai2-9b"):
        print(f"  [!] {model} runs natively only; drop --container.")
        return 1
    if spec is None:
        print(f"  [!] Unknown --model {model!r}; choose one of: "
              + ", ".join(sorted(BONSAI_LOCAL_MODELS)))
        return 1
    image = os.environ.get("AITHER_BONSAI_IMAGE", spec["image"])
    from adk.local_backends import bonsai_container_name
    name = bonsai_container_name()
    port = int(
        getattr(args, "port", 0)
        or os.environ.get("AITHER_BONSAI_PORT", str(BONSAI_LOCAL_PORT))
    )
    gpus = os.environ.get("AITHER_BONSAI_GPUS", "all")

    if not shutil.which("docker"):
        print("  [!] Docker not found. Install Docker Desktop, or use `adk up` with a cloud provider.")
        return 1

    if getattr(args, "stop", False):
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        print(f"  [+] Stopped and removed {name}.")
        return 0

    # Use the GPU when the nvidia runtime is available; else CPU (llama.cpp handles both).
    gpu_args = []
    probe = subprocess.run(["docker", "info", "--format", "{{json .Runtimes}}"], capture_output=True, text=True)
    if "nvidia" in (probe.stdout or ""):
        gpu_args = ["--gpus", gpus]

    # A mounted model brings its own weights and server arguments; a baked image needs
    # neither, so both lists stay empty for the Bonsai entries.
    gguf_file = spec.get("gguf_file", "")
    gguf_path = _bonsai_local_gguf_path(spec) if gguf_file else ""
    mount_args: list[str] = []
    server_args: list[str] = []
    if gguf_file:
        gpu_args = []  # the mounted tier's image is CPU-only; see BONSAI_LOCAL_MODELS
        mount_args = ["-v", f"{gguf_path}:/models/{gguf_file}:ro"]
        server_args = ["-m", f"/models/{gguf_file}", "--host", "0.0.0.0", "--port", "8090",
                       "-ngl", "0", "-c", "8192"]

    run_cmd = [
        "docker", "run", "-d", "--name", name, "--restart", "unless-stopped",
        *gpu_args, *mount_args, "-p", f"127.0.0.1:{port}:8090", image, *server_args,
    ]

    if getattr(args, "dry_run", False):
        print(f"  [dry-run] would run {spec['label']} locally:")
        print("    model      :", model, "--", spec["weights"])
        if gguf_file:
            print("    image      :", image, f"({spec['release']})")
            print("    weights at :", gguf_path,
                  "(present)" if _bonsai_local_gguf_present(spec, gguf_path)
                  else "(not present; downloaded and sha256-checked on a real run)")
        else:
            print("    image      :", image, f"(PrismML fork {spec['release']}; stock llama.cpp "
                  "cannot serve ternary Bonsai)")
        print("    serve on   : http://localhost:%d  (/health, /v1/chat/completions)" % port)
        print("    gpu        :", "yes (nvidia runtime)" if gpu_args else "no — CPU (AVX) fallback")
        print("    command    :", shlex.join(run_cmd))
        print("  Then the Living OS at aitherium.com auto-detects it and chats on your box.")
        print(f"    agents via : auto-detected (adk status / adk start), or adk run --backend bonsai-local"
              if port == BONSAI_LOCAL_PORT else
              f"    agents via : adk backend set bonsai-local --base-url http://localhost:{port}/v1")
        return 0

    # Reuse an existing container if already up.
    existing = subprocess.run(["docker", "ps", "-q", "-f", f"name=^{name}$"], capture_output=True, text=True)
    if (existing.stdout or "").strip():
        print(f"  [=] {name} already running on :{port}.")
        return 0
    if gguf_file and not _bonsai_local_gguf_present(spec, gguf_path):
        if os.path.exists(gguf_path):
            # Something else is already there (another quant, a directory, the user's own
            # file named by AITHER_BONSAI_GGUF). Never overwrite it.
            print(f"  [!] {gguf_path} exists but is not the catalogued {gguf_file} "
                  f"({spec.get('gguf_bytes')} bytes). Move it, or point AITHER_BONSAI_GGUF "
                  "at a path that does not exist yet. Nothing was changed.")
            return 1
        print(f"  [*] Downloading {spec['weights']} to {gguf_path} ...")
        if not _bonsai_local_fetch_gguf(spec, gguf_path):
            return 1
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)  # clear any stopped remnant

    print(f"  [*] Starting {spec['label']} ({image}) on :{port} ...")
    res = subprocess.run(run_cmd, capture_output=True, text=True)
    if res.returncode != 0:
        err = (res.stderr or "").strip()
        if gguf_file:
            print(f"  [!] docker run failed for {image}: {err}")
        elif "No such image" in err or "not found" in err:
            print(f"  [!] Image {image} not present. Build/pull it first (PrismML llama.cpp fork "
                  f"{spec['release']} + {spec['weights']} baked), then re-run "
                  f"`adk bonsai-local --model {model}`.")
        else:
            print(f"  [!] docker run failed: {err}")
        return 1

    # Poll health.
    import urllib.request
    import time
    healthy = False
    # A mounted GGUF is read from disk at start; give it longer than a baked image.
    for _ in range(90 if gguf_file else 30):
        try:
            with urllib.request.urlopen(f"http://localhost:{port}/health", timeout=2) as r:
                if r.status == 200:
                    healthy = True
                    break
        except Exception:
            time.sleep(2)
    if healthy:
        print(f"  [+] {spec['label']} live on http://localhost:{port} — open aitherium.com; "
              "it'll chat on your hardware.")
        _bonsai_local_save_backend(port, model)
        return 0
    print(f"  [!] Container started but :{port}/health didn't come up in time. "
          f"Check `docker logs {name}`.")
    return 1


def cmd_down(args):
    """Stop the running agent + tunnel and remove its autostart entry."""
    from adk import agent_daemon as daemon

    import httpx

    st = daemon.read_status()
    if not st:
        print("  No agent is running (no status file).")
        return 0

    if daemon.kill_pid(st.get("tunnel_pid")):
        print("  [+] Tunnel stopped.")
    if daemon.kill_pid(st.get("relay_pid")):
        print(f"  [+] Left the company room {st.get('room') or ''}".rstrip() + ".")
    if daemon.kill_pid(st.get("server_pid")):
        print("  [+] Agent stopped.")

    # Best-effort deregister from the fleet.
    if st.get("registered") and st.get("name"):
        saved = load_saved_config()
        token = saved.get("api_key", "") or os.environ.get("AITHER_PORTAL_TOKEN", "")
        portal = (st.get("portal") or _control_plane()).rstrip("/")
        try:
            hdrs = {"Authorization": f"Bearer {token}"} if token else {}
            httpx.request("DELETE",
                          f"{portal}/api/genesis/v1/agent/agent-endpoints/{st['name']}",
                          headers=hdrs, timeout=10)
            print("  [+] Deregistered from the fleet.")
        except (httpx.HTTPError, OSError):
            pass

    if not getattr(args, "keep_autostart", False):
        if daemon.remove_autostart():
            print("  [+] Autostart removed.")

    daemon.clear_status()
    return 0


def cmd_reregister(args):
    """Re-register one or more endpoints with their new A2A public keys.

    Useful for backfilling existing endpoints that were registered before
    public_key support was added. Fetches the endpoint(s) from the registry
    and re-sends the registration with the current agent's public key.

    Usage:
        adk reregister --name <endpoint>  # Re-register one endpoint
        adk reregister --all              # Re-register all endpoints for this agent
    """
    import httpx

    name = getattr(args, "name", None)
    all_endpoints = bool(getattr(args, "all", False))

    if not name and not all_endpoints:
        print("  Error: provide --name <endpoint> or --all")
        return 1

    # Load config and token
    saved = load_saved_config()
    token = (getattr(args, "token", "") or os.environ.get("AITHER_PORTAL_TOKEN", "")
             or saved.get("api_key", "") or saved.get("access_token", ""))
    if not token:
        print("  Error: Not authenticated. Run: adk login")
        return 1

    portal = (getattr(args, "portal", "") or _control_plane()).rstrip("/")

    # Get current public key
    from adk.a2a_identity import get_a2a_public_key
    public_key = get_a2a_public_key()

    hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

    if all_endpoints:
        # Fetch all endpoints, then re-register each with updated public_key
        try:
            list_url = f"{portal}/api/genesis/v1/agent/agent-endpoints"
            list_resp = httpx.get(list_url, headers=hdrs, timeout=20)
            if list_resp.status_code != 200:
                print(f"  Error: Could not fetch endpoint list ({list_resp.status_code})")
                return 1
            endpoints = list_resp.json()
            if not isinstance(endpoints, list):
                endpoints = endpoints.get("data", []) if isinstance(endpoints, dict) else []
        except (httpx.HTTPError, OSError, ValueError) as e:
            print(f"  Error: Failed to fetch endpoints: {e}")
            return 1

        if not endpoints:
            print("  No endpoints found to re-register.")
            return 0

        print(f"  Re-registering {len(endpoints)} endpoint(s) with public_key...")
        success_count = 0
        for ep in endpoints:
            ep_name = ep.get("name", "")
            if not ep_name:
                continue
            # Re-register with updated public_key
            reg_url = f"{portal}/api/genesis/v1/agent/agent-endpoints/{ep_name}"
            ep_copy = dict(ep)
            ep_copy["public_key"] = public_key
            try:
                rr = httpx.put(reg_url, json=ep_copy, headers=hdrs, timeout=20)
                if rr.status_code < 300:
                    print(f"    [+] {ep_name}")
                    success_count += 1
                else:
                    print(f"    [!] {ep_name} ({rr.status_code})")
            except (httpx.HTTPError, OSError) as e:
                print(f"    [!] {ep_name}: {e}")
        print(f"  Re-registered {success_count}/{len(endpoints)} endpoint(s).")
        return 0 if success_count == len(endpoints) else 1
    else:
        # Re-register single endpoint
        print(f"  Re-registering {name} with public_key...")
        # Fetch current endpoint details
        get_url = f"{portal}/api/genesis/v1/agent/agent-endpoints/{name}"
        try:
            get_resp = httpx.get(get_url, headers=hdrs, timeout=20)
            if get_resp.status_code != 200:
                print(f"  Error: Endpoint not found or access denied ({get_resp.status_code})")
                return 1
            ep = get_resp.json()
        except (httpx.HTTPError, OSError, ValueError) as e:
            print(f"  Error: Failed to fetch endpoint: {e}")
            return 1

        # Update with new public_key
        ep["public_key"] = public_key

        # Re-register
        reg_url = f"{portal}/api/genesis/v1/agent/agent-endpoints/{name}"
        try:
            rr = httpx.put(reg_url, json=ep, headers=hdrs, timeout=20)
            if rr.status_code < 300:
                print(f"  [+] {name} re-registered with public_key: {public_key[:16]}...")
                return 0
            else:
                print(f"  Error: Re-registration failed ({rr.status_code})")
                print(f"  Response: {rr.text[:300]}")
                return 1
        except (httpx.HTTPError, OSError) as e:
            print(f"  Error: {e}")
            return 1


def _provision_qdrant() -> tuple[bool, str, str]:
    """Provision local Qdrant for adk stack.

    Generates/loads API key from config, starts container if needed.
    Returns (success, url, api_key).
    """
    import secrets
    import subprocess

    saved = load_saved_config()
    api_key = saved.get("qdrant_api_key", "").strip()

    # Generate if missing
    if not api_key:
        api_key = secrets.token_urlsafe(32)
        save_saved_config({"qdrant_api_key": api_key})
        print("  [+] Generated Qdrant API key")

    # Start the container, VERIFYING the start actually succeeded — a failed
    # `docker start` must not be reported as success (gate finding).
    try:
        subprocess.run(
            ["docker", "inspect", "aitheros-workspace-qdrant"],
            capture_output=True, timeout=5, check=False
        )
        start = subprocess.run(
            ["docker", "start", "aitheros-workspace-qdrant"],
            capture_output=True, timeout=5, check=False
        )
        if start.returncode != 0:
            print(f"  [!] Failed to start Qdrant: {start.stderr.decode(errors='replace').strip()}")
            print("      AITHER_FLEET_QDRANT_URL=http://localhost:6333")
            print("      AITHER_FLEET_QDRANT_API_KEY=<qdrant_api_key in ~/.aither/config.yaml>")
            return False, "", api_key
        print("  [+] Qdrant container is running")
    except (OSError, subprocess.TimeoutExpired):
        # Docker not available; just return config for manual setup
        print("  [!] Docker not available; set env manually:")
        print("      AITHER_FLEET_QDRANT_URL=http://localhost:6333")
        print("      AITHER_FLEET_QDRANT_API_KEY=<qdrant_api_key in ~/.aither/config.yaml>")
        return False, "", api_key

    # Set env for this process + child processes — but a customer's explicit
    # AITHER_FLEET_QDRANT_URL/API_KEY takes precedence (gate finding: don't
    # clobber a pre-existing setup).
    url = "http://localhost:6333"
    if not os.environ.get("AITHER_FLEET_QDRANT_URL"):
        os.environ["AITHER_FLEET_QDRANT_URL"] = url
    if not os.environ.get("AITHER_FLEET_QDRANT_API_KEY"):
        os.environ["AITHER_FLEET_QDRANT_API_KEY"] = api_key
    save_saved_config({
        "qdrant_url": url,
        "qdrant_api_key": api_key,
    })
    return True, url, api_key


def cmd_register(args):
    """Register a new Aitherium account."""
    import asyncio
    import getpass

    async def _register():
        from adk.elysium import Elysium

        email = args.email
        password = args.password

        # Interactive prompts when flags are omitted
        if not email:
            email = input("  Email: ").strip()
        if not password:
            password = getpass.getpass("  Password: ")

        if not email or not password:
            print("  Error: email and password are required.")
            return 1

        print()
        print(f"  Registering {email}...")

        ely = Elysium()
        try:
            result = await ely.register(email, password)
        except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
            print(f"  Error: {exc}")
            return 1

        user_id = result.get("user_id", "")
        api_key = result.get("api_key", "")

        if api_key:
            save_saved_config({"api_key": api_key, "email": email})
            print("  API key saved to ~/.aither/config.json")

        print()
        print(f"  Account created (user_id: {user_id}).")
        print("  Check your email to verify, then run: aither connect")
        return 0

    return asyncio.run(_register())


# ---------------------------------------------------------------------------
# adk login / whoami / logout — device flow auth (RFC 8628)
# ---------------------------------------------------------------------------

_DEFAULT_IDENTITY_URL = "https://api.aitherium.com"


def _derive_cloud_endpoints(identity_url: str) -> dict | None:
    """Map the identity/portal URL a user logged into → their workspace's
    data-plane endpoints (inference + MCP + identity).

    The Aitherium cloud serves both OpenAI-compatible inference (``/v1/*``)
    and the MCP protocol (``/mcp``) from ``mcp.aitherium.com`` (see the
    platform tunnel routing config). We only auto-derive for the known
    aitherium.com topology; localhost and unknown hosts return None so we
    never clobber a local-dev or bespoke sovereign setup with a guess.
    """
    from urllib.parse import urlparse

    host = (urlparse(identity_url).hostname or "").lower()
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        return None
    if host == "aitherium.com" or host.endswith(".aitherium.com"):
        return {
            "api_url": "https://mcp.aitherium.com",
            "mcp_url": "https://mcp.aitherium.com/mcp",
            "inference_url": "https://mcp.aitherium.com/v1",
            "identity_url": "https://idp.aitherium.com",
        }
    return None


def _keeps_own_inference_url(saved: dict) -> bool:
    """True when the saved inference_url is the user's own (not the Aitherium
    cloud) — a login/doctor save must then leave it alone.

    The old rule also required ``default_backend``; a desktop configured by
    ``adk setup`` (inference_url = its own MicroScheduler, no default_backend)
    had its spine rewritten to mcp.aitherium.com/v1 on every login, and every
    agent on that box 403'd on a free-tier token (measured 2026-10-17).
    """
    from urllib.parse import urlparse

    url = (saved.get("inference_url") or "").strip()
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if not host:
        return False
    return not (host == "aitherium.com" or host.endswith(".aitherium.com"))


def _persist_workspace_endpoints(identity_url: str) -> dict | None:
    """After login, write the workspace endpoints to ~/.aither/config.json AND
    ~/.aither/shell.yaml so the `aither` REPL connects to the cloud with no
    manual env vars. Returns the endpoints, or None if nothing was derived.
    """
    eps = _derive_cloud_endpoints(identity_url)
    if not eps:
        return None

    # 1) config.json — Python SDK + `adk whoami`.
    # A user who ran `adk backend set vllm --base-url http://127.0.0.1:8080/v1`
    # (what install-bonsai.sh --with-adk does) and then logs in again must NOT
    # have inference_url rewritten to the cloud: default_backend stays "vllm",
    # the router dials mcp.aitherium.com/v1 with no key, and every chat 401s
    # (measured 2026-09-12). Keep the local endpoint; the cloud one still lands
    # in api_url/mcp_url/identity_url and in gateway_inference_url.
    to_save = dict(eps)
    try:
        saved = load_saved_config()
    except Exception:  # noqa: BLE001 — a config read failure must not block login
        saved = {}
    if _keeps_own_inference_url(saved):
        to_save["gateway_inference_url"] = to_save.pop("inference_url")
    # Also preserve a local/custom api_url (e.g. http://127.0.0.1:9001 or :10001) or prefer
    # a live local awdk daemon over the bare edge gateway https://mcp.aitherium.com.
    from urllib.parse import urlparse
    from adk import daemon_endpoint

    daemon_url = daemon_endpoint.resolve_daemon_url()
    local_api = saved.get("api_url", "").strip()
    prefer_local_api = ""
    if local_api and _keeps_own_inference_url({"inference_url": local_api}):
        prefer_local_api = local_api
    else:
        parsed_daemon = urlparse(daemon_url)
        d_host = parsed_daemon.hostname or daemon_endpoint.DEFAULT_HOST
        d_port = parsed_daemon.port or daemon_endpoint.DEFAULT_PORT
        if daemon_endpoint._is_listening(d_host, d_port):
            prefer_local_api = daemon_url
    if prefer_local_api:
        to_save["gateway_api_url"] = to_save["api_url"]
        to_save["api_url"] = prefer_local_api
    save_saved_config(to_save)

    # 2) shell.yaml — the TS `aither` shell reads api_url/mcp_url/identity_url.
    try:
        aither_home_env = os.environ.get("AITHER_HOME", "").strip()
        cfg_dir = Path(aither_home_env) if aither_home_env else (Path.home() / ".aither")
        cfg_dir.mkdir(parents=True, exist_ok=True)
        shell_yaml = cfg_dir / "shell.yaml"
        existing: dict[str, str] = {}
        if shell_yaml.exists():
            for line in shell_yaml.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or ":" not in line:
                    continue
                key, _, value = line.partition(":")
                existing[key.strip()] = value.strip()

        # Check whether the immutable system layer declares offline: true.
        awsh_root = Path(os.environ.get("AWNIX_AWSH_ROOT", "").strip() or "/")
        system_shell_yaml = awsh_root / "usr" / "lib" / "awsh" / "shell.yaml"
        system_offline = False
        if system_shell_yaml.is_file():
            try:
                for line in system_shell_yaml.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#") or ":" not in line:
                        continue
                    k, _, v = line.partition(":")
                    if k.strip() == "offline" and v.strip().lower() in ("true", "1", "yes", "on"):
                        system_offline = True
                        break
            except OSError:
                pass

        existing_api = existing.get("api_url", "").strip()
        if system_offline:
            loopback_api = (
                existing_api
                if existing_api and _keeps_own_inference_url({"inference_url": existing_api})
                else (prefer_local_api or daemon_url)
            )
            existing["api_url"] = loopback_api
            existing.pop("mcp_url", None)
            existing.pop("identity_url", None)
        else:
            shell_api = (
                existing_api
                if existing_api and _keeps_own_inference_url({"inference_url": existing_api})
                else (prefer_local_api or eps["api_url"])
            )
            existing.update({
                "api_url": shell_api,
                "mcp_url": eps["mcp_url"],
                "identity_url": eps["identity_url"],
            })
        shell_yaml.write_text(
            "\n".join(f"{k}: {v}" for k, v in existing.items()) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass  # config.json still carries the endpoints

    return eps


def _persist_shell_auth(identity_url: str, eps: dict | None, result: dict) -> bool:
    """Mirror the login into ~/.aither/auth.json so the `aither` (npm) shell
    picks up the token + cloud endpoint without a second login.

    `adk login` historically wrote only ~/.aither/config.json, but the
    TypeScript shell reads its token from auth.json — so one login left the
    REPL unauthenticated. Best-effort: never fails the login.
    """
    try:
        from adk.credentials import save_login
        from adk.shell.auth import build_profile_from_response
    except Exception:
        return False
    genesis_url = (eps or {}).get("api_url") or identity_url
    try:
        profile = build_profile_from_response(identity_url, genesis_url, result)
        user_obj = profile.get("user") if isinstance(profile.get("user"), dict) else {}
        if not user_obj and isinstance(result.get("user"), dict):
            user_obj = dict(result["user"])
        tenant_ref = str(user_obj.get("tenant_id") or user_obj.get("tenant_slug") or "").strip()
        scopes_val = result.get("scopes") if isinstance(result.get("scopes"), list) else None
        extra_fields = {"genesis_url": genesis_url, "endpoint": identity_url}
        if result.get("account_tier"):
            extra_fields["account_tier"] = str(result["account_tier"])
        if result.get("account_tier_label"):
            extra_fields["account_tier_label"] = str(result["account_tier_label"])
        # Tenant-isolated profile in ~/.aither/auth.json keyed by <host>::<tenant>.
        save_login(
            identity_url,
            profile["access_token"],
            profile.get("expires_at", ""),
            str(profile.get("token_type") or "session"),
            user_obj,
            tenant=tenant_ref,
            scopes=scopes_val,
            extra=extra_fields,
        )
        return True
    except Exception:
        return False


def _resolve_identity_url(url: str) -> str:
    """Resolve the AitherIdentity API host from a portal/identity URL.

    The device-flow API (`/auth/device/code|token`) lives on AitherIdentity
    (prod: idp.aitherium.com), NOT the Veil/portal frontend (portal/veil
    .aitherium.com) — those 307-redirect API auth calls to `/login`. For the
    known aitherium.com topology, map to the idp host; otherwise (localhost /
    bespoke sovereign) use the URL as-is.
    """
    eps = _derive_cloud_endpoints(url)
    return (eps["identity_url"] if eps else url).rstrip("/")


def _post_json_resilient(
    url: str,
    payload: dict,
    headers: dict,
    *,
    attempt_timeout: int = 15,
    total_budget: float = 90.0,
) -> dict:
    """POST JSON with retry/backoff over TRANSIENT failures, returning parsed JSON.

    Why this exists: the first request to a just-restarted security-core (or
    through a cold Cloudflare tunnel) can be slow or briefly return 5xx
    (502/503/504/520-530) while it warms its vault/DB connections. A single-shot
    request dies in that window -- the #1 cause of "Cannot reach idp.aitherium.com"
    on `adk login`. We retry transient failures with exponential backoff up to
    `total_budget` seconds so login sails through the cold-start window. Genuine
    client errors (4xx other than 408/429) fail fast and are NOT masked.
    """
    import json as _json
    import time as _time
    import urllib.request as _ur
    import urllib.error as _ue

    _TRANSIENT = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 527, 530}  # noqa: N806 — deliberate constant-style set of transient HTTP codes
    body = _json.dumps(payload).encode()
    deadline = _time.time() + total_budget
    delay = 2.0
    attempt = 0
    printed = False
    last_exc = None
    while True:
        attempt += 1
        req = _ur.Request(url, data=body, headers=headers, method="POST")
        try:
            with _ur.urlopen(req, timeout=attempt_timeout) as resp:
                result = _json.loads(resp.read())
            if printed:
                print(" ok")
            return result
        except _ue.HTTPError as exc:
            if exc.code not in _TRANSIENT:
                if printed:
                    print()
                raise  # genuine error -- surface it, don't retry or mask
            last_exc = exc
        except (_ue.URLError, OSError) as exc:
            last_exc = exc
        remaining = deadline - _time.time()
        if remaining <= 0:
            if printed:
                print()
            raise RuntimeError(
                f"Cannot reach {url} after {attempt} attempts over "
                f"{int(total_budget)}s (last error: {last_exc}). The service may "
                f"be starting up -- wait a few seconds and run `adk login` again."
            )
        if not printed:
            print("  Service waking up (cold start) -- retrying", end="", flush=True)
            printed = True
        print(".", end="", flush=True)
        _time.sleep(min(delay, remaining))
        delay = min(delay * 1.5, 10.0)


def _open_browser_quiet(url: str) -> bool:
    """Open *url* in the user's browser without `xdg-open` stderr spam on WSL2 or headless Linux."""
    if not url:
        return False
    if sys.platform.startswith("linux"):
        is_wsl = bool(os.environ.get("WSL_DISTRO_NAME"))
        if not is_wsl:
            try:
                is_wsl = "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
            except OSError:
                is_wsl = False
        if is_wsl:
            for cmd in (
                ["/mnt/c/Windows/System32/cmd.exe", "/c", "start", "", url],
                ["cmd.exe", "/c", "start", "", url],
            ):
                if cmd[0].startswith("/") and not Path(cmd[0]).is_file():
                    continue
                try:
                    subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return True
                except OSError:
                    continue
            return False
        if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            return False
    try:
        return bool(webbrowser.open(url))
    except (OSError, webbrowser.Error):
        return False


DEFAULT_LOGIN_SCOPES = "whoami chat packs:read"


def _normalize_login_scopes(raw) -> str:
    """Normalize `--scope` flag value(s) into a clean space-separated scope string."""
    if not raw:
        return DEFAULT_LOGIN_SCOPES
    parts: list[str] = []
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    for item in items:
        for tok in str(item or "").replace(",", " ").split():
            t = tok.strip()
            if t and t not in parts:
                parts.append(t)
    return " ".join(parts) if parts else DEFAULT_LOGIN_SCOPES


def _verify_returned_tenant(user: dict, expected_tenant: str) -> None:
    """Client-side fail-closed guard: refuse to store a token for the wrong tenant."""
    want = (expected_tenant or "").strip()
    if not want:
        return
    from adk.credentials import tenant_matches
    tid = str((user or {}).get("tenant_id") or "").strip()
    slug = str((user or {}).get("tenant_slug") or "").strip()
    if not tenant_matches(want, tid, slug):
        got = f"{slug} ({tid})" if (slug and tid and slug != tid) else (tid or slug or "unknown")
        raise RuntimeError(
            f"Tenant mismatch: requested --tenant '{want}', but the approved account "
            f"belongs to '{got}'. Refusing to store token (fail closed)."
        )


def _device_flow_login(
    identity_url: str,
    client_name: str = "adk",
    on_code=None,
    email: str = "",
    *,
    scopes: str = "",
    expected_tenant: str = "",
    workspace: str = "",
) -> dict:
    """Run RFC 8628 device code flow. Returns token response dict or raises.

    ``on_code(user_code, verification_uri, expires_in)``, when given, replaces the
    terminal print + browser open: a headless caller (the harness daemon's autolink)
    hands the approve link to the owner's phone instead of a desktop nobody watches.
    """
    import json as _json
    import time
    import urllib.request
    import urllib.error

    # A real User-Agent: idp.* sits behind Cloudflare, which 403s urllib's default
    # "Python-urllib/3.x" UA as a bot. Without this, device flow fails before it starts.
    try:
        from adk import __version__ as _v
    except Exception:  # noqa: BLE001
        _v = "0"
    _ua = f"awdk/{_v} ({client_name})"
    effective_scopes = _normalize_login_scopes(scopes)
    req_payload: dict = {"client_name": client_name, "scopes": effective_scopes}
    if email:
        req_payload["email"] = email
    if expected_tenant:
        req_payload["expected_tenant"] = expected_tenant.strip()
    if workspace:
        req_payload["workspace"] = workspace.strip()

    # Step 1: Request device code. Resilient: the first call after a fleet
    # restart can be slow or briefly 5xx while security-core warms its vault/DB,
    # so retry transient failures with backoff instead of dying on attempt 1.
    try:
        data = _post_json_resilient(
            f"{identity_url}/auth/device/code",
            req_payload,
            {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": _ua},
        )
    except RuntimeError:
        raise  # already a clear, budget-exhausted message
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"Cannot reach {identity_url}: {exc}") from exc

    user_code = data["user_code"]
    device_code = data["device_code"]
    verification_uri = data.get("verification_uri_complete") or data.get("verification_uri", "")
    interval = max(2, int(data.get("interval", 5)))
    expires_in = int(data.get("expires_in", 900))

    # Step 2: Show code + open browser -- or hand it to the caller.
    if on_code is not None:
        on_code(user_code, verification_uri, expires_in)
        return _poll_device_token(identity_url, device_code, interval, expires_in, _ua)
    print()
    print(f"  Your code: {user_code}")
    print(f"  Scopes:    {effective_scopes}")
    if expected_tenant:
        print(f"  Tenant:    {expected_tenant.strip()} (strict — fail closed on mismatch)")
    if workspace:
        print(f"  Workspace: {workspace.strip()}")
    print()
    phone_url = f"https://app.aitherium.com/auth/device?code={user_code}"
    try:
        from adk.term_qr import print_qr as _print_qr
        if _print_qr(phone_url, indent="  "):
            print("  Scan with your phone camera (opens Aither app -> review & Approve)")
            print()
    except Exception:  # noqa: BLE001 -- QR is convenience, text links still follow
        pass
    print(f"  Phone app: Aither -> Settings -> Link a device -> {user_code}")
    print(f"  CLI (from any signed-in machine): adk auth approve {user_code}")
    print(f"  Browser:   {verification_uri}")
    print()

    _open_browser_quiet(verification_uri)

    print("  Waiting for explicit approval in browser", end="", flush=True)

    # Step 3: Poll for token
    deadline = time.time() + expires_in
    while time.time() < deadline:
        time.sleep(interval)
        poll_data = _json.dumps({"device_code": device_code}).encode()
        poll_req = urllib.request.Request(
            f"{identity_url}/auth/device/token",
            data=poll_data,
            headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": _ua},
            method="POST",
        )
        try:
            with urllib.request.urlopen(poll_req, timeout=10) as resp:
                result = _json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 403):
                try:
                    err_body = _json.loads(exc.read())
                    detail = err_body.get("detail", "")
                except (ValueError, OSError):
                    detail = ""
                if detail == "expired_token":
                    print()
                    raise RuntimeError("Device code expired. Run `adk login` again.")
                if detail == "invalid_device_code":
                    print()
                    raise RuntimeError("Invalid device code. Run `adk login` again.")
                if detail == "access_denied":
                    print()
                    raise RuntimeError("Device sign-in was denied in the browser.")
                if detail == "tenant_mismatch" or exc.code == 403:
                    print()
                    raise RuntimeError(
                        f"Tenant mismatch: the browser account did not match requested tenant "
                        f"'{expected_tenant}'. Token was NOT issued."
                    )
            print(".", end="", flush=True)
            continue
        except (urllib.error.URLError, OSError):
            print(".", end="", flush=True)
            continue

        status = result.get("status", "")
        if status == "authorization_pending":
            print(".", end="", flush=True)
            continue
        if result.get("access_token"):
            print(" approved!")
            return result
        # Unknown status — keep polling
        print(".", end="", flush=True)

    print()
    raise RuntimeError("Timed out waiting for approval. Run `adk login` again.")


def _poll_device_token(
    identity_url: str, device_code: str, interval: int, expires_in: int, ua: str,
) -> dict:
    """Quiet poll for the device-flow token. Raises RuntimeError on expiry/refusal."""
    import json as _json
    import time
    import urllib.error
    import urllib.request

    deadline = time.time() + expires_in
    body = _json.dumps({"device_code": device_code}).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": ua}
    while time.time() < deadline:
        time.sleep(interval)
        req = urllib.request.Request(f"{identity_url}/auth/device/token", data=body,
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = _json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = ""
            if exc.code in (400, 403):
                try:
                    detail = _json.loads(exc.read()).get("detail", "")
                except (ValueError, OSError):
                    detail = ""
            if detail in ("expired_token", "invalid_device_code", "access_denied", "tenant_mismatch") or exc.code == 403:
                raise RuntimeError(f"device code {detail or 'refused'}") from exc
            continue
        except (urllib.error.URLError, OSError):
            continue
        if result.get("access_token"):
            return result
    raise RuntimeError("device code expired")


def complete_device_login(
    identity_url: str, result: dict, sync: bool = True, *, expected_tenant: str = ""
) -> str:
    """Persist a device-flow token exactly as `adk login` does. Returns the username.

    Shared by `adk login` and the daemon's autolink so a headless sign-in leaves the
    SAME files behind (config, license, workspace endpoints, shell auth profile).
    Fails closed before writing any file if ``expected_tenant`` does not match.
    """
    token = result.get("access_token", "")
    if not token:
        raise RuntimeError("no token in the device-flow response")
    user = result.get("user", {}) if isinstance(result.get("user"), dict) else {}
    _verify_returned_tenant(user, expected_tenant)
    config_update = {"api_key": token}
    if user.get("tenant_id"):
        config_update["tenant_id"] = user["tenant_id"]
    if user.get("tenant_slug"):
        config_update["tenant_slug"] = user["tenant_slug"]
    if user.get("username"):
        config_update["username"] = user["username"]
    if user.get("email"):
        config_update["email"] = user["email"]
    if result.get("scopes"):
        config_update["scopes"] = result["scopes"]
    if result.get("account_tier"):
        config_update["account_tier"] = result["account_tier"]
    save_saved_config(config_update)
    _save_account_license(result)
    eps = _persist_workspace_endpoints(identity_url)
    _persist_shell_auth(identity_url, eps, result)
    if sync:
        try:
            import asyncio as _aio

            from adk.sync.secrets import SecretsSync
            _aio.run(SecretsSync(api_key=token).sync())
        except Exception as exc:  # noqa: BLE001 -- sync is a convenience, not a gate
            sys.stderr.write(f"  (vault sync skipped: {type(exc).__name__})" + chr(10))
    return str(user.get("username") or "")


def _github_device_flow_login(identity_url: str, client_name: str = "adk") -> dict:
    """Log in with a GitHub identity via GitHub's device flow.

    Identity drives GitHub's RFC-8628 device flow server-side (the GitHub
    client secret never touches the CLI) and mints an Aither session token from
    the GitHub identity. Returns the same {access_token, ...} shape as
    `_device_flow_login`, so callers are interchangeable.
    """
    import json as _json
    import time
    import urllib.request
    import urllib.error
    import webbrowser

    try:
        from adk import __version__ as _v
    except Exception:  # noqa: BLE001
        _v = "0"
    _ua = f"awdk/{_v} ({client_name})"
    _hdrs = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": _ua}

    try:
        data = _post_json_resilient(f"{identity_url}/auth/github/device/start", {}, _hdrs)
    except RuntimeError:
        raise
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"Cannot reach {identity_url}: {exc}") from exc

    handle = data.get("handle")
    user_code = data.get("user_code", "")
    verification_uri = data.get("verification_uri", "https://github.com/login/device")
    interval = max(2, int(data.get("interval", 5)))
    expires_in = int(data.get("expires_in", 900))
    if not handle or not user_code:
        raise RuntimeError("GitHub device start returned no code. Try `adk login` (email) instead.")

    print()
    print(f"  Your GitHub code: {user_code}")
    print()
    print(f"  Opening browser to: {verification_uri}")
    print("  (If it doesn't open, visit the URL manually and enter the code)")
    print()
    _open_browser_quiet(verification_uri)
    print("  Waiting for GitHub approval", end="", flush=True)

    deadline = time.time() + expires_in
    while time.time() < deadline:
        time.sleep(interval)
        poll_req = urllib.request.Request(
            f"{identity_url}/auth/github/device/poll",
            data=_json.dumps({"handle": handle}).encode(),
            headers=_hdrs,
            method="POST",
        )
        try:
            with urllib.request.urlopen(poll_req, timeout=10) as resp:
                result = _json.loads(resp.read())
        except urllib.error.HTTPError:
            print(".", end="", flush=True)
            continue
        except (urllib.error.URLError, OSError):
            print(".", end="", flush=True)
            continue
        status = result.get("status", "")
        if status == "pending":
            interval = max(interval, int(result.get("interval", interval)))
            print(".", end="", flush=True)
            continue
        if status == "error":
            print()
            raise RuntimeError(f"GitHub login failed: {result.get('error', 'unknown')}. Run `adk login --github` again.")
        if status == "complete" and result.get("access_token"):
            print(" approved!")
            return result
        print(".", end="", flush=True)

    print()
    raise RuntimeError("Timed out waiting for GitHub approval. Run `adk login --github` again.")


def _save_account_license(result: dict) -> str:
    """Persist the account's signed license from a login/sync result.

    Delegates to :func:`adk.account_license.save_account_license`: the base64 outer
    ``license_key`` becomes ``~/.aither/license.json`` (the ACCOUNT license), and a
    verified OFFLINE license already there is moved to ``~/.aither/licenses/`` first
    so its packs stay active. Returns the tier, or "" if none/failed. Fail-soft.
    """
    from adk.account_license import save_account_license

    return save_account_license(str(result.get("license_key") or ""),
                                str(result.get("tier") or ""))


#: The next step after a sign-in: connect accounts in the Connections window.
LOGIN_CONNECT_HINT = "Next: connect your accounts → adk connectors connect github"


def cmd_login(args) -> int:
    """Authenticate with Aitherium — device flow, email/password, or API key."""

    identity_url = (args.portal_url or os.getenv("AITHER_PORTAL_URL", _DEFAULT_IDENTITY_URL)).rstrip("/")

    # Path 1: Direct API key
    api_key = getattr(args, "api_key", None)
    if api_key:
        save_saved_config({"api_key": api_key})
        print("  API key saved to ~/.aither/config.json")
        eps = _persist_workspace_endpoints(identity_url)
        _persist_shell_auth(identity_url, eps, {"access_token": api_key, "token_type": "api_key", "user": {}})
        if eps:
            print(f"  Workspace endpoints configured → {eps['api_url']}")
        return 0

    # Path 2: Email/password
    email = getattr(args, "email", None)
    if email:
        import asyncio
        import getpass
        password = getattr(args, "password", None) or getpass.getpass("  Password: ")
        if not password:
            print("  Error: password required.")
            return 1

        async def _login():
            from adk.elysium import Elysium
            ely = Elysium(gateway_url=identity_url)
            try:
                result = await ely.login(email, password)
            except (ConnectionError, OSError, RuntimeError) as exc:
                print(f"  Error: {exc}")
                return 1
            token = result.get("token", "")
            if token:
                save_saved_config({"api_key": token, "email": email})
                print(f"  Logged in as {email}")
                print("  Token saved to ~/.aither/config.json")
                eps = _persist_workspace_endpoints(identity_url)
                _persist_shell_auth(identity_url, eps, result)
                if eps:
                    print(f"  Workspace endpoints configured → {eps['api_url']}")
                return 0
            print(f"  Login failed: {result}")
            return 1

        return asyncio.run(_login())

    # Path 3: Device flow (default — opens browser)
    expected_tenant = (getattr(args, "tenant", None) or "").strip()
    workspace_hint = (getattr(args, "workspace", None) or "").strip()
    requested_scopes = _normalize_login_scopes(getattr(args, "scope", None))

    print()
    print("  AitherOS Login")
    print("  ==============")
    try:
        # Device flow must hit AitherIdentity (idp.*), not the portal frontend.
        if getattr(args, "github", False):
            result = _github_device_flow_login(_resolve_identity_url(identity_url))
        else:
            result = _device_flow_login(
                _resolve_identity_url(identity_url),
                scopes=requested_scopes,
                expected_tenant=expected_tenant,
                workspace=workspace_hint,
            )
    except RuntimeError as exc:
        print(f"  Error: {exc}")
        return 1

    token = result.get("access_token", "")
    user = result.get("user", {})
    if not token:
        print("  Error: no token in response.")
        return 1

    # Client-side fail-closed tenant check BEFORE writing a single byte to disk.
    try:
        _verify_returned_tenant(user if isinstance(user, dict) else {}, expected_tenant)
    except RuntimeError as exc:
        print(f"  Error: {exc}")
        return 1

    # Save token (with tenant + email + scopes + account_tier metadata)
    config_update = {"api_key": token}
    if isinstance(user, dict):
        if user.get("tenant_id"):
            config_update["tenant_id"] = user["tenant_id"]
        if user.get("tenant_slug"):
            config_update["tenant_slug"] = user["tenant_slug"]
        if user.get("username"):
            config_update["username"] = user["username"]
        if user.get("email"):
            config_update["email"] = user["email"]
        if user.get("account_tier"):
            config_update["account_tier"] = user["account_tier"]
    if result.get("scopes"):
        config_update["scopes"] = result["scopes"]
    if result.get("account_tier"):
        config_update["account_tier"] = result["account_tier"]
    save_saved_config(config_update)

    # Persist the account's Ed25519 license so pack entitlements (can_use_formbridge,
    # can_use_untether, can_use_computer_use, ...) flow from the USER'S AitherIdentity
    # account into this runtime. AitherIdentity's device-flow already fetches it from
    # ACTA (/v1/billing/license) and returns it here — previously it was dropped, so
    # LicenseManager fell back to COMMUNITY (free) and every premium pack gated closed.
    # LicenseManager reads ~/.aither/license.json as the {payload, signature} envelope.
    license_tier = _save_account_license(result)
    if not license_tier:
        # An Identity that predates the account license returns an HMAC string
        # (or nothing); ask for the signed account license with the new session.
        try:
            from adk.account_license import sync_account_license
            _sync = sync_account_license(_resolve_identity_url(identity_url), token)
            license_tier = _sync.get("tier") or ""
        except Exception:  # noqa: BLE001 -- a license hiccup never fails login
            license_tier = ""

    eps = _persist_workspace_endpoints(identity_url)
    _persist_shell_auth(identity_url, eps, result)

    # Auto-sync the account's secrets vault into the local encrypted keyring so a
    # just-logged-in user has their keys (BYO provider keys, tokens) available
    # immediately. The #1 onboarding gap was that `adk secret sync` was manual and
    # nobody ran it after login. Best-effort — a sync hiccup must NEVER fail login.
    # Opt out with `adk login --no-sync`.
    synced_count = None
    if not getattr(args, "no_sync", False):
        try:
            import asyncio as _aio
            from adk.sync.secrets import SecretsSync
            _synced = _aio.run(SecretsSync(api_key=token).sync())
            synced_count = len(_synced) if _synced is not None else 0
        except Exception:  # noqa: BLE001 — sync is a convenience, not a gate
            synced_count = -1

    username = user.get("username", "") if isinstance(user, dict) else ""
    user_email = user.get("email", "") if isinstance(user, dict) else ""
    user_tid = user.get("tenant_id", "") if isinstance(user, dict) else ""
    user_tslug = user.get("tenant_slug", "") if isinstance(user, dict) else ""
    tier_label = (
        result.get("account_tier_label")
        or (user.get("account_tier_label") if isinstance(user, dict) else "")
        or result.get("account_tier")
        or ""
    )
    granted_scopes = result.get("scopes") or []
    print()
    print(f"  Logged in{' as ' + (user_email or username) if (user_email or username) else ''}!")
    if user_tid or user_tslug:
        t_disp = f"{user_tslug} ({user_tid})" if (user_tslug and user_tid and user_tslug != user_tid) else (user_tid or user_tslug)
        print(f"  Tenant:    {t_disp}")
    if tier_label:
        print(f"  Account:   {tier_label}")
    if granted_scopes:
        print(f"  Scopes:    {' '.join(str(s) for s in granted_scopes)}")
    print("  Token saved to ~/.aither/config.json and ~/.aither/auth.json (tenant-isolated)")
    if license_tier:
        print(f"  License saved → tier '{license_tier}' (pack entitlements active)")
        # Post-purchase: a Grid checkout lands here as a SKU in the licence.
        try:
            from adk.licensing import reset_license_manager
            reset_license_manager()  # the cached manager predates the new licence
            for line in _grid_post_purchase_steps():
                print(line)
        except Exception as exc:  # noqa: BLE001 — a nudge must never fail login
            import logging as _logging
            _logging.getLogger("adk.cli").debug("grid post-purchase hint skipped: %s", exc)
    if eps:
        print(f"  Workspace endpoints configured → {eps['api_url']} (inference + MCP)")
    if synced_count is not None and synced_count >= 0:
        print(f"  Vault synced → {synced_count} secret(s) available locally")
    elif synced_count == -1:
        print("  (vault sync skipped — run `adk secret sync` to pull your keys)")
    print(f"  {LOGIN_CONNECT_HINT}")
    print()
    return 0


def _local_license_tier() -> str:
    """Entitlement tier the pack gates actually use, or "" when only the free tier.

    Resolved by adk.licensing (account license + offline licenses, verified), so
    `whoami` never reports a second, differently-derived answer.
    """
    try:
        from adk.licensing import LicenseManager, Tier

        lic = LicenseManager().license
    except Exception:  # noqa: BLE001
        return ""
    if lic.source == "default" and lic.tier is Tier.COMMUNITY:
        return ""
    return lic.tier.value


def cmd_whoami(args) -> int:
    """Show current auth status and entitlement tier."""
    saved = load_saved_config()
    api_key = saved.get("api_key", "")
    username = saved.get("username", "")
    email = saved.get("email", "")
    tenant_id = saved.get("tenant_id", "")
    tenant_slug = saved.get("tenant_slug", "")
    account_tier = saved.get("account_tier", "")
    scopes = saved.get("scopes", [])
    backend = saved.get("setup_backend", saved.get("default_backend", ""))
    inference_url = saved.get("inference_url", "")

    # `adk license sync` refreshes the account license (GET /auth/license on
    # AitherIdentity); `whoami` only reports what is installed.
    tier = _local_license_tier()

    if getattr(args, "json", False):
        import json as _json
        out = {
            "logged_in": bool(api_key or backend),
            "username": username,
            "email": email,
            "tenant_id": tenant_id,
            "tenant_slug": tenant_slug,
            "account_tier": account_tier,
            "scopes": scopes if isinstance(scopes, list) else [],
            "tier": tier,
            "entitled": bool(tier) and tier.lower() not in ("", "free", "community"),
            "backend": backend,
            "inference_url": inference_url,
            "api_key_present": bool(api_key),
        }
        print(_json.dumps(out, indent=2))
        # Exit code carries the answer too, so a script can gate on it without
        # parsing: 0 = authenticated, 1 = not.
        return 0 if (api_key or backend) else 1

    if not api_key and not backend:
        print("  Not logged in. Run: adk login")
        return 1

    print()
    print("  AitherOS Identity")
    print("  =================")
    if username:
        print(f"  User:      {username}")
    if email:
        print(f"  Email:     {email}")
    if api_key:
        # Mask the key
        if len(api_key) > 16:
            print(f"  API key:   {_key_hint(api_key)}")
        else:
            print("  API key:   (set)")
    if tenant_id or tenant_slug:
        t_disp = f"{tenant_slug} ({tenant_id})" if (tenant_slug and tenant_id and tenant_slug != tenant_id) else (tenant_id or tenant_slug)
        print(f"  Tenant:    {t_disp}")
    if account_tier:
        print(f"  Account:   {account_tier}")
    if scopes:
        s_str = " ".join(str(s) for s in scopes) if isinstance(scopes, list) else str(scopes)
        print(f"  Scopes:    {s_str}")
    if backend:
        print(f"  Backend:   {backend}")
    if inference_url:
        print(f"  Inference: {inference_url}")
    print(f"  Tier:      {tier or 'free (no paid entitlement)'}")
    if not tier:
        print("  (bought a plan? run `adk login` again to pick up the new tier)")
    print()
    return 0


def cmd_logout(args) -> int:
    """Clear saved auth tokens."""
    import json as _json
    config_path = Path.home() / ".aither" / "config.json"
    if config_path.exists():
        try:
            config = _json.loads(config_path.read_text())
        except (OSError, ValueError):
            config = {}
        for key in ("api_key", "username", "email", "tenant_id"):
            config.pop(key, None)
        config_path.write_text(_json.dumps(config, indent=2))
        print("  Logged out. Auth tokens cleared from ~/.aither/config.json")
    else:
        print("  No config found — already logged out.")

    # Also clear auth.json active profile if it exists
    try:
        from adk.credentials import clear_active_profile

        if clear_active_profile():
            print("  Cleared active profile in ~/.aither/auth.json")
    except Exception as exc:  # noqa: BLE001 — logout must finish; say what was left
        print(f"  Could not clear the active profile in ~/.aither/auth.json: {exc}")
    return 0


def cmd_ambient(args) -> int:
    """Terminal sensor for the ambient expertise loop."""
    from adk import ambient as amb

    action = getattr(args, "ambient_command", None)

    if action == "install":
        print(amb.install_hook(args.shell))
        print("The hook reports finished commands so the agent can research what")
        print("you get stuck on. Disable anytime with AITHER_AMBIENT=0.")
        return 0

    if action == "uninstall":
        print(amb.uninstall_hook(args.shell))
        return 0

    if action == "report":
        try:
            data = json.loads(args.payload)
        except json.JSONDecodeError as e:
            print(f"bad payload: {e}", file=sys.stderr)
            return 1
        result = amb.observe_command(
            command=data.get("command", ""),
            exit_code=int(data.get("exit_code", 0)),
            cwd=data.get("cwd", ""),
            error_text=data.get("error", ""),
        )
        # The hook discards this; printing keeps `aither ambient report` usable
        # by hand, which is how you debug a sensor that looks installed and is
        # silently 401ing.
        print(json.dumps(result))
        return 0

    if action == "brief":
        result = amb.brief(args.locator, args.surface)
        if result.get("available"):
            print(f"Topic: {result.get('topic')}\n")
            print(result.get("brief", ""))
        else:
            print(f"Nothing known yet — {result.get('reason', 'no data')}")
        return 0

    if action == "status":
        import urllib.request

        url = f"{amb.DEFAULT_GENESIS.rstrip('/')}/ambient/stats"
        try:
            req = urllib.request.Request(url, headers=amb._auth_headers())
            with urllib.request.urlopen(req, timeout=8) as resp:
                print(json.dumps(json.loads(resp.read().decode("utf-8")), indent=2))
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"could not reach {url}: {e}", file=sys.stderr)
            return 1

    print("usage: aither ambient {install|uninstall|report|brief|status}")
    return 1


def cmd_balance(args) -> int:
    """Show your Aitherium wallet: balance, bought/earned/spent, recent ledger, how to buy.

    Reads GET <gateway>/v1/wallet (and /v1/wallet/ledger with --ledger N) with your
    saved key. The same answer the workspace, awsh and the MCP wallet_status tool show.
    """
    import requests

    from adk._tls import tls_verify

    saved = load_saved_config()
    api_key = saved.get("api_key", "")
    if not api_key:
        print("  Error: Not logged in. Run: adk login")
        return 1
    gateway = (getattr(args, "gateway", None) or os.environ.get("AITHER_GATEWAY_URL")
               or saved.get("gateway_url") or "https://gateway.aitherium.com").rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}", "User-Agent": "awdk"}

    def _get(path: str, **params):
        # Never disable verification: this request carries a bearer token.
        return requests.get(f"{gateway}{path}", headers=headers, params=params or None,
                            timeout=15, verify=tls_verify())

    try:
        resp = _get("/v1/wallet")
    except requests.RequestException as exc:
        print(f"  Error: could not reach {gateway}: {exc}")
        return 1
    if resp.status_code == 401:
        print("  Error: your key was not accepted. Run: adk login")
        return 1
    if resp.status_code != 200:
        print(f"  Error: wallet answered HTTP {resp.status_code}: {resp.text[:200]}")
        return 1
    w = resp.json()

    if getattr(args, "json", False):
        out = {"wallet": w}
        n = int(getattr(args, "ledger", 0) or 0)
        if n:
            out["ledger"] = _get("/v1/wallet/ledger", limit=n).json()
        print(json.dumps(out, indent=2))
        return 0

    per_usd = int(w.get("credits_per_usd") or 1000)
    print()
    print("  Aitherium Wallet")
    print("  ════════════════")
    print(f"  Balance:   {int(w.get('balance', 0)):,} tokens  (~${int(w.get('balance', 0)) / per_usd:,.2f})")
    print(f"  Plan:      {w.get('plan', 'free')}")
    print()
    print(f"  Bought:    {int(w.get('bought', 0)):,}")
    print(f"  Earned:    {int(w.get('earned', 0)):,}   (contribute compute: adk volunteer)")
    print(f"  Granted:   {int(w.get('granted', 0)):,}")
    print(f"  Spent:     {int(w.get('spent', 0)):,}")
    n = int(getattr(args, "ledger", 0) or 0)
    if n:
        rows = _get("/v1/wallet/ledger", limit=n).json().get("events", [])
        print()
        print("  Recent activity")
        print("  ───────────────")
        for e in rows:
            sign = "+" if e.get("delta", 0) > 0 else ""
            print(f"  {str(e.get('at', ''))[:19]}  {sign}{int(e.get('delta', 0)):>9,}  "
                  f"{e.get('type', '')}")
    buy = w.get("buy") or {}
    print()
    print("  Buy more")
    print("  ────────")
    if buy.get("card"):
        print(f"  Card:      {buy['card']}")
    if buy.get("x402_quote"):
        print(f"  USDC:      {buy['x402_quote']}  (x402; agents pay and retry)")
    print()
    return 0


def cmd_x_session(args) -> int:
    """Bootstrap / inspect the browser-transport X session.

    The autonomous X poster (browser transport) needs a logged-in x.com session
    stored in the fleet's local vault. This never handles a password: it takes an
    ALREADY logged-in session — exported from a browser you are signed into — and
    hands it to the fleet's verify-and-store endpoint, which proves it is live
    before persisting it. The Awconnect extension does the same thing with a
    single click; this is the headless/operator path.

    Export a state file with any of:
      * the Awconnect sidepanel "Sync X session" (no file needed — it POSTs
        directly), or
      * `playwright open --save-storage=x_state.json x.com` after logging in, or
      * any tool that writes a Playwright storage_state JSON.
    """
    import json as _json

    import requests

    from adk._tls import tls_verify

    sub = getattr(args, "x_session_command", None)

    # Fleet endpoints, host-side. Genesis LB terminates plain HTTP on 8001; the
    # worker serves the same router on 8159 (TLS). Try both.
    bases = [
        ("http://localhost:8001", False),
        ("https://localhost:8159", tls_verify()),
    ]
    saved = load_saved_config()
    api_key = saved.get("api_key", "")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _call(method, path, body=None):
        # Try each base; a 404 means THIS host does not serve the route (Genesis
        # bakes its code and lacks /social/x/* until rebuilt), so fall through to
        # the next base rather than reporting the 404. Only a non-404 response —
        # or the last base — is authoritative. Without this the worker's real
        # verdict is shadowed by Genesis's 404 (the route lives on the worker).
        last = None
        last_404 = None
        for base, verify in bases:
            try:
                url = f"{base}{path}"
                resp = requests.request(
                    method, url, headers=headers, json=body, timeout=90, verify=verify
                )
                data = resp.json()
                if resp.status_code == 404:
                    last_404 = (resp.status_code, data)
                    continue
                return resp.status_code, data
            except Exception as exc:  # noqa: BLE001 — try the next base
                last = exc
        if last_404 is not None:
            return last_404
        return 0, {"error": f"no fleet endpoint reachable: {last}"}

    if sub == "status":
        code, data = _call("GET", "/social/x/session-status")
        print(_json.dumps(data, indent=2))
        return 0 if data.get("connected") else 1

    if sub == "import":
        state_path = getattr(args, "state", None)
        if not state_path:
            print("  Error: --state <file.json> is required for import")
            return 1
        try:
            with open(state_path, encoding="utf-8") as fh:
                state = _json.load(fh)
        except Exception as exc:  # noqa: BLE001
            print(f"  Error: could not read {state_path}: {exc}")
            return 1
        # Accept either a full storage_state or {"cookies": [...]}.
        body = {"storage_state": state} if "cookies" in state else state
        code, data = _call("POST", "/social/x/import-session", body)
        if data.get("ok"):
            print(f"  Stored a verified X session for @{data.get('handle')} "
                  f"({data.get('cookie_count')} cookies).")
            print("  Flip x_autopost.enabled=true in config/social.yaml to go live.")
            return 0
        print(f"  Import failed ({data.get('reason')}): {data.get('error')}")
        return 1

    print("  Usage: adk x-session {import --state <file.json> | status}")
    return 1


def cmd_connect(args):
    """Connect to AitherOS — detect local LLMs, activate cloud, join mesh."""
    import asyncio

    # ── Elysium desktop connect shortcut ──
    if getattr(args, "elysium", None):
        return _connect_elysium(args)

    async def _connect():
        from adk.elysium import Elysium

        print()
        print("  AitherOS Connect")
        print("  ================")
        print()

        # ── 1. Local inference ─────────────────────────────────────
        print("  LOCAL INFERENCE")
        print("  ───────────────")
        backends_found = []
        import httpx

        # vLLM (preferred — enables true concurrent/parallel agents)
        for port in [8000, 8100, 8101, 8102, 8120, 8209, 8201, 8202, 8203]:
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    resp = await client.get(f"http://localhost:{port}/v1/models")
                    if resp.status_code == 200:
                        data = resp.json()
                        models = [m["id"] for m in data.get("data", [])]
                        backends_found.append(("vllm", models))
                        print(f"  [OK] vLLM (:{port}) — {', '.join(models[:3])}")
            except Exception:
                pass

        # llama.cpp (llama-server; `adk setup llamacpp` default port 8200)
        for port in [8200, 8080]:
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    resp = await client.get(f"http://localhost:{port}/v1/models")
                    if resp.status_code == 200:
                        data = resp.json()
                        models = [m["id"] for m in data.get("data", [])]
                        backends_found.append(("llamacpp", models))
                        print(f"  [OK] llama.cpp (:{port}) — {', '.join(models[:3])}")
            except Exception:
                pass

        if not backends_found:
            print("  [--] No local LLM backends found")
            print("       Run 'aither setup' to auto-configure vLLM (recommended)")
            print("       Or a native llama.cpp server: adk setup llamacpp")

        # ── 2. Cloud acceleration ──────────────────────────────────
        print()
        print("  CLOUD ACCELERATION (Elysium)")
        print("  ────────────────────────────")

        # Resolve API key: flag > env > saved config
        api_key = args.api_key or os.environ.get("AITHER_API_KEY", "")
        if not api_key:
            saved = load_saved_config()
            api_key = saved.get("api_key", "")

        gateway_ok = False
        models_available = []
        balance_info = {}

        if api_key:
            print(f"  [OK] API key: {_key_hint(api_key)}")

            # Test inference endpoint
            try:
                async with httpx.AsyncClient(timeout=5.0, headers={
                    "Authorization": f"Bearer {api_key}",
                }) as client:
                    resp = await client.get("https://mcp.aitherium.com/health")
                    if resp.status_code == 200:
                        print("  [OK] Inference gateway: mcp.aitherium.com")
            except Exception:
                print("  [!!] Inference gateway: unreachable")

            # Fetch models
            try:
                async with httpx.AsyncClient(timeout=5.0, headers={
                    "Authorization": f"Bearer {api_key}",
                }) as client:
                    resp = await client.get("https://mcp.aitherium.com/v1/models")
                    if resp.status_code == 200:
                        data = resp.json()
                        models_available = [m["id"] for m in data.get("data", []) if m.get("accessible", True)]
                        if models_available:
                            print(f"  [OK] Models: {', '.join(models_available[:5])}")
                            if len(models_available) > 5:
                                print(f"       + {len(models_available) - 5} more")
            except Exception:
                pass

            # Test gateway + balance
            try:
                async with httpx.AsyncClient(timeout=5.0, headers={
                    "Authorization": f"Bearer {api_key}",
                }) as client:
                    resp = await client.get("https://gateway.aitherium.com/health")
                    if resp.status_code == 200:
                        gateway_ok = True
                        print("  [OK] Gateway: gateway.aitherium.com")

                    # gateway.aitherium.com answers 404 for /v1/* — the v1 API
                    # plane lives on mcp.aitherium.com (measured 2026-08-31:
                    # 404 on gateway vs 401-with-auth on mcp). On the old host
                    # this check silently never fired and the Plan/Balance line
                    # never printed.
                    resp = await client.get("https://mcp.aitherium.com/v1/billing/balance")
                    if resp.status_code == 200:
                        balance_info = resp.json()
                        plan = balance_info.get("plan", "free")
                        bal = balance_info.get("balance", 0)
                        print(f"  [OK] Plan: {plan} | Balance: {bal} tokens")
            except Exception:
                pass
        else:
            print("  [--] No API key found")
            print()
            print("  No account? Run: aither register")
            print()
            print("  Or set an existing key:")
            print("    aither connect --api-key aither_sk_live_...")
            print()
            print("  What you get with Elysium:")
            print("    - Cloud inference (no local GPU needed)")
            print("    - 100+ MCP tools (code search, memory, training)")
            print("    - AitherMesh — share compute with other nodes")
            print("    - Agent marketplace — discover and use community agents")

        # ── 2b. Tenant info ────────────────────────────────────────
        tenant_info = {}
        if api_key and gateway_ok:
            ely = Elysium(api_key=api_key)
            tenant_info = await ely.fetch_tenant_info()
            if tenant_info:
                tid = tenant_info.get("tenant_id", "unknown")
                tier = tenant_info.get("tier", tenant_info.get("plan", "unknown"))
                role = tenant_info.get("role", "member")
                print(f"  [OK] Tenant: {tid} | Tier: {tier} | Role: {role}")

        # ── 3. MCP tools ──────────────────────────────────────────
        print()
        print("  MCP TOOLS")
        print("  ─────────")

        # Local awnode
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get("http://localhost:8080/health")
                if resp.status_code == 200:
                    data = resp.json()
                    mode = data.get("mode", "unknown")
                    print(f"  [OK] awnode (local): port 8080, mode={mode}")
        except Exception:
            print("  [--] awnode (local): not running")

        # Cloud MCP
        if api_key and gateway_ok:
            print("  [OK] MCP Gateway (cloud): mcp.aitherium.com")
        elif api_key:
            print("  [--] MCP Gateway (cloud): gateway unreachable")
            # A status line that says a thing is down and stops there leaves the
            # user with nowhere to go. Self-hosting is the answer to exactly this
            # situation, so offer it here rather than making them find it.
            from adk.config import self_host_hint
            print(f"       {self_host_hint()}")
        else:
            print("  [--] MCP Gateway (cloud): needs API key")

        # ── 4. Mesh network ────────────────────────────────────────
        print()
        print("  MESH NETWORK (AitherNet)")
        print("  ────────────────────────")
        if api_key and gateway_ok:
            try:
                async with httpx.AsyncClient(timeout=5.0, headers={
                    "Authorization": f"Bearer {api_key}",
                }) as client:
                    # same wrong-host class as the balance probe above:
                    # /v1/mesh/status exists on mcp.aitherium.com, not gateway
                    resp = await client.get("https://mcp.aitherium.com/v1/mesh/status")
                    if resp.status_code == 200:
                        mesh = resp.json()
                        nodes = mesh.get("total_nodes", 0)
                        print(f"  [OK] Mesh active — {nodes} node(s) online")
                    else:
                        print("  [--] Mesh status unknown")
            except Exception:
                print("  [--] Mesh: not connected")
        else:
            print("  [--] Mesh: needs API key + gateway")
            print("       Join the mesh to share compute and accelerate inference")

        # ── 5. Save config ─────────────────────────────────────────
        if args.save:
            save_data = {
                "gateway_url": "https://gateway.aitherium.com",
                "gateway_inference_url": "https://mcp.aitherium.com/v1",
            }
            # Same rule as _persist_workspace_endpoints: a user-set local backend
            # (adk backend set vllm --base-url http://127.0.0.1:8080/v1) keeps its
            # inference_url; only an unconfigured box adopts the cloud one.
            try:
                _prior = load_saved_config()
            except Exception:  # noqa: BLE001
                _prior = {}
            if not _keeps_own_inference_url(_prior):
                save_data["inference_url"] = "https://mcp.aitherium.com/v1"
                if backends_found:
                    save_data["default_backend"] = backends_found[0][0]
            if api_key:
                save_data["api_key"] = api_key
            if tenant_info.get("tenant_id"):
                save_data["tenant_id"] = tenant_info["tenant_id"]

            config_path = save_saved_config(save_data)
            print(f"\n  Config saved to {config_path}")

        # ── Summary ───────────────────────────────────────────────
        print()
        print("  " + "=" * 48)
        local_count = sum(len(m) for _, m in backends_found)
        cloud_count = len(models_available)
        total_models = local_count + cloud_count

        if total_models > 0:
            parts = []
            if local_count:
                parts.append(f"{local_count} local")
            if cloud_count:
                parts.append(f"{cloud_count} cloud")
            print(f"  READY — {total_models} models ({', '.join(parts)})")
            print()
            print("  Next steps:")
            print("    aither init my-agent       # Create an agent")
            print("    cd my-agent && python agent.py")
            if not api_key:
                print()
                print("  Want more? Connect to Elysium for cloud acceleration:")
                print("    aither connect --api-key aither_sk_live_...")
        elif api_key:
            print("  CLOUD MODE — using Elysium for inference")
            print()
            print("  Next steps:")
            print("    aither init my-agent       # Create an agent")
            print("    cd my-agent && python agent.py")
        else:
            print("  NO BACKEND — run a local llama.cpp server or connect to Elysium")
            print()
            print("  Option A (local):  adk setup llamacpp")
            print("  Option B (cloud):  aither connect --api-key aither_sk_live_...")
            print("  No account?        aither register")

        # ── Tier comparison ───────────────────────────────────────
        if not api_key or (api_key and balance_info.get("plan") == "free"):
            print()
            print("  " + "-" * 48)
            print("  TIERS")
            print()
            print("  Free       Your GPU, your models, basic MCP tools")
            print("  Pro        + Cloud inference, 100+ MCP tools, mesh compute")
            print("  Enterprise + Sovereign deployment, full AitherOS, RBAC,")
            print("               tenant isolation, training pipelines")
            print()
            print("  https://aitherium.com/pricing")

        # ── OpenClaw detection ───────────────────────────────────
        from pathlib import Path as _Path
        openclaw_dir = _Path.home() / ".openclaw"
        if openclaw_dir.exists():
            import json as _oc_json
            oc_config = {}
            oc_config_path = openclaw_dir / "openclaw.json"
            if oc_config_path.exists():
                try:
                    oc_config = _oc_json.loads(oc_config_path.read_text(encoding="utf-8"))
                except Exception:
                    pass
            already = any("aither" in k.lower() for k in oc_config.get("mcpServers", {}))
            if not already:
                print()
                print("  " + "-" * 48)
                print("  OPENCLAW DETECTED")
                print()
                print("  Connect OpenClaw to AitherOS agent fleet:")
                print("    adk integrate openclaw")
                print()
                print("  This gives OpenClaw access to 29 agents, swarm coding,")
                print("  memory graph, and 100+ MCP tools.")

        print()
        return 0

    return asyncio.run(_connect())


def _strip_think_tags(text: str) -> str:
    """Remove <think>...</think> reasoning blocks from LLM output."""
    # Closed tags (including <thinking>)
    text = re.sub(r'<think(?:ing)?>[\s\S]*?</think(?:ing)?>', '', text, flags=re.IGNORECASE)
    # Unclosed trailing tag
    text = re.sub(r'<think(?:ing)?>[^<]*$', '', text, flags=re.IGNORECASE)
    return text.strip()


def cmd_ui(args):
    """Manage the agent's swappable web UI pack (ls / set / path)."""
    from adk.server import (
        _ui_packs_dir,
        list_ui_packs,
        load_ui_pack,
        resolve_ui_pack_name,
    )
    action = getattr(args, "ui_command", None) or "ls"

    if action == "ls":
        packs = list_ui_packs()
        current = resolve_ui_pack_name()
        print("\n  Agent UI packs")
        print("  " + "=" * 56)
        for name, src in sorted(packs.items()):
            mark = "*" if name == current else " "
            where = "custom drop-in" if src not in ("builtin", "packaged") else src
            print(f"   {mark} {name:<18} ({where})")
        print("  " + "-" * 56)
        print(f"  selected: {current}   (drop custom packs in {_ui_packs_dir()})")
        print("  swap with:  adk ui set <name>")
        return 0

    if action == "set":
        name = getattr(args, "name", None)
        if not name:
            print("ERROR: usage: adk ui set <name>  (see 'adk ui ls')")
            return 1
        packs = list_ui_packs()
        if name not in packs:
            print(f"ERROR: no UI pack named '{name}'. Available: {', '.join(sorted(packs))}")
            print(f"  (or drop a folder with index.html into {_ui_packs_dir()}/{name}/)")
            return 1
        from adk.config import save_saved_config
        path = save_saved_config({"agent_ui": name})
        print(f"✓ Agent UI pack set to '{name}' (saved to {path}).")
        print("  Reload the agent page (or restart `adk up`) to see it.")
        return 0

    if action == "path":
        current = resolve_ui_pack_name()
        html = load_ui_pack(current)
        print(f"selected pack : {current}")
        print(f"drop-in dir   : {_ui_packs_dir()}")
        print(f"resolves      : {'OK (%d bytes)' % len(html) if html else 'MISSING'}")
        return 0

    print("usage: adk ui [ls | set <name> | path]")
    return 1


async def _stream_to_agent(ref, message: str) -> None:
    """Stream a completion FROM a mesh agent, protocol-aware. The remote agent runs
    on ITS OWN inference backend (that's the whole point)."""
    import sys
    if ref.chat_protocol == "openai":
        # Raw OpenAI-compatible inference server (llama.cpp / vllm).
        from adk.llm.base import Message
        from adk.llm.openai_compat import OpenAIProvider
        base = ref.invoke_url.rstrip("/")
        if not base.endswith("/v1"):
            base = base + "/v1"
        prov = OpenAIProvider(base_url=base, default_model=ref.model or "")
        got = False
        async for chunk in prov.chat_stream([Message(role="user", content=message)],
                                            max_tokens=1024):
            text = getattr(chunk, "content", "") or ""
            if text:
                got = True
                sys.stdout.write(text)
                sys.stdout.flush()
        if not got:
            # Some reasoning models (e.g. Bonsai) emit only reasoning_content on short
            # replies; fall back to a non-streaming completion so the user sees output.
            resp = await prov.chat([Message(role="user", content=message)], max_tokens=1024)
            sys.stdout.write(getattr(resp, "content", "") or "(no content)")
        print()
    elif ref.chat_protocol == "aitheros":
        # An AitherOS platform service (Atlas): POST /chat, one JSON reply.
        # If the container stalls (e.g. upstream :8150 queue), fail over to
        # the local :8099 adk daemon when healthy so the persona still answers.
        from adk.aitheros_chat import AitherOSChatError, chat as _aitheros_chat
        try:
            aitheros_timeout = float(os.environ.get("ADK_AITHEROS_CHAT_TIMEOUT_S", "25"))
        except ValueError:
            aitheros_timeout = 25.0
        try:
            sys.stdout.write(
                await _aitheros_chat(
                    ref.invoke_url,
                    message,
                    read_timeout=aitheros_timeout,
                    connect_timeout=min(3.0, aitheros_timeout),
                )
            )
            print()
        except AitherOSChatError as primary_exc:
            exc_msg = str(primary_exc)
            if not (
                exc_msg.startswith("could not reach ")
                or exc_msg.startswith(("502 ", "503 ", "504 "))
            ):
                raise
            daemon_url = os.environ.get("AITHER_DAEMON_URL", "http://127.0.0.1:8099").rstrip("/")
            import httpx
            try:
                async with httpx.AsyncClient(timeout=2.0) as _hc:
                    _hr = await _hc.get(f"{daemon_url}/health")
                if _hr.status_code != 200:
                    raise primary_exc
            except AitherOSChatError:
                raise
            except Exception:
                raise primary_exc
            from adk.shell.genesis_client import GenesisClient
            client = GenesisClient(base_url=daemon_url)
            async for chunk in client.chat_stream(message, persona=ref.name, model=ref.model or None):
                sys.stdout.write(chunk)
                sys.stdout.flush()
            print()
    else:
        # A full adk agent server — its own /chat/stream, its own backend.
        from adk.shell.genesis_client import GenesisClient
        client = GenesisClient(base_url=ref.invoke_url)
        async for chunk in client.chat_stream(message, persona=ref.name, model=ref.model or None):
            sys.stdout.write(chunk)
            sys.stdout.flush()
        print()


def cmd_agents(args) -> int:
    """Discover + list every agent in the mesh (name, where, what inference)."""
    import asyncio
    from adk.mesh_discovery import discover_agents
    fmt = getattr(args, "format", "table")
    agents, warnings = asyncio.run(discover_agents())
    if fmt == "json":
        import json
        print(json.dumps({"agents": [a.to_dict() for a in agents],
                          "warnings": warnings}, indent=2))
        return 0
    print("\n  Mesh Agents")
    print("  " + "=" * 80)
    if not agents:
        print("  (none discovered)")
    else:
        print(f"  {'NAME':<22}{'REACH':<9}{'MODEL':<24}{'BACKEND':<11}{'STATUS'}")
        print("  " + "-" * 80)
        for a in agents:
            print(f"  {a.name[:21]:<22}{a.reach[:8]:<9}"
                  f"{(a.model or '-')[:23]:<24}{(a.provider_hint or '-')[:10]:<11}{a.status}")
    for w in warnings:
        print(f"  ! {w}")
    print("  " + "-" * 80)
    print("  chat:   adk chat <name> \"message\"")
    print("  invoke: adk invoke <name> <skill> [--arg k=v]")
    print("  add an endpoint: ~/.aither/agents.json (name, invoke_url, model, provider_hint)")
    return 0


def cmd_agent(args) -> int:
    """Run and manage host-tier agent loops."""
    import subprocess
    import json
    from pathlib import Path

    agent_cmd = getattr(args, "agent_command", None)

    from adk.agent_binding_client import BINDING_VERBS
    if agent_cmd in BINDING_VERBS:
        from adk.agent_binding_client import run as _run_binding
        return _run_binding(args)

    if agent_cmd == "run":
        agent_name = getattr(args, "name", None)
        if not agent_name:
            print("usage: adk agent run <name>")
            return 1

        daemon_url = getattr(args, "daemon_url", "http://127.0.0.1:8362")
        token = getattr(args, "token", "") or os.environ.get("AITHER_HARNESS_TOKEN", "")
        room = getattr(args, "room", "main")
        interval = getattr(args, "interval", 5.0)
        foreground = getattr(args, "foreground", False)

        # Build the command
        argv = [
            sys.executable, "-m", "adk.agent_loop_cmd",
            agent_name,
            "--daemon-url", daemon_url,
            "--room", room,
            "--interval", str(interval),
        ]
        if token:
            argv.extend(["--token", token])

        if foreground:
            # Run in foreground
            env = dict(os.environ)
            return subprocess.call(argv, env=env)
        else:
            # Detach as a background process
            from adk.agent_daemon import spawn_detached
            log_path = Path.home() / ".aither" / "logs" / f"agent-{agent_name}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            pid = spawn_detached(argv, log_path)
            print(f"[+] Agent '{agent_name}' started (pid={pid})")
            print(f"    Log: {log_path}")
            print(f"    Check status: adk agent status {agent_name}")
            return 0

    elif agent_cmd == "list":
        aither_home = Path.home() / ".aither"
        status_path = aither_home / "adk-up.json"

        if not status_path.exists():
            print("No agents running.")
            return 0

        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
            agents = data.get("agents", {})
            if not agents:
                print("No agents running.")
                return 0

            print("\n  Running Agent Loops")
            print("  " + "=" * 80)
            print(f"  {'NAME':<20}{'PID':<10}{'STATUS':<15}{'ROOM':<10}{'STARTED'}")
            print("  " + "-" * 80)

            import time
            for name, agent_info in agents.items():
                pid = agent_info.get("pid")
                room = agent_info.get("room", "?")
                started_at = agent_info.get("started_at", 0)
                started_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started_at))

                # Check if process is alive
                from adk.agent_daemon import pid_alive
                alive = pid_alive(pid)
                status = "alive" if alive else "dead"

                print(f"  {name:<20}{pid:<10}{status:<15}{room:<10}{started_str}")

            print("  " + "-" * 80)
            return 0
        except Exception as exc:
            print(f"Error reading status: {exc}", file=sys.stderr)
            return 1

    elif agent_cmd == "status":
        agent_name = getattr(args, "name", None)
        if not agent_name:
            print("usage: adk agent status <name>")
            return 1

        aither_home = Path.home() / ".aither"
        status_path = aither_home / "adk-up.json"

        if not status_path.exists():
            print(f"Agent '{agent_name}' is not running.")
            return 1

        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
            agents = data.get("agents", {})
            agent_info = agents.get(agent_name)

            if not agent_info:
                print(f"Agent '{agent_name}' is not running.")
                return 1

            pid = agent_info.get("pid")
            from adk.agent_daemon import pid_alive
            alive = pid_alive(pid)

            print(f"\n  Agent: {agent_name}")
            print(f"  Status: {'alive' if alive else 'dead'}")
            print(f"  PID: {pid}")
            print(f"  Room: {agent_info.get('room', '?')}")
            print(f"  Session: {agent_info.get('session_id', '?')}")
            print(f"  Actor ID: {agent_info.get('actor_id', '?')}")

            import time
            started_at = agent_info.get("started_at", 0)
            started_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started_at))
            print(f"  Started: {started_str}")

            if alive:
                print(f"\n  → See status file: {status_path}")
                print(f"  → Kill: adk agent stop {agent_name}")
            print()
            return 0
        except Exception as exc:
            print(f"Error reading status: {exc}", file=sys.stderr)
            return 1

    elif agent_cmd == "stop":
        agent_name = getattr(args, "name", None)
        if not agent_name:
            print("usage: adk agent stop <name>")
            return 1

        aither_home = Path.home() / ".aither"
        status_path = aither_home / "adk-up.json"

        if not status_path.exists():
            print(f"Agent '{agent_name}' is not running.")
            return 1

        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
            agents = data.get("agents", {})
            agent_info = agents.get(agent_name)

            if not agent_info:
                print(f"Agent '{agent_name}' is not running.")
                return 1

            pid = agent_info.get("pid")
            from adk.agent_daemon import pid_alive, kill_pid

            if not pid_alive(pid):
                print(f"Agent '{agent_name}' (pid={pid}) is already dead.")
                # Clean up status
                del agents[agent_name]
                status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                return 0

            print(f"Stopping agent '{agent_name}' (pid={pid})...")
            if kill_pid(pid):
                print("[+] Agent stopped.")
                # Clean up status
                del agents[agent_name]
                status_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                return 0
            else:
                print("[-] Failed to stop agent.", file=sys.stderr)
                return 1
        except Exception as exc:
            print(f"Error stopping agent: {exc}", file=sys.stderr)
            return 1

    else:
        print("usage: adk agent [run|list|status|stop]")
        print()
        print("  run <name>      Start a host-tier agent loop")
        print("  list            List running agent loops")
        print("  status <name>   Show status of an agent")
        print("  stop <name>     Stop a running agent")
        print("  bind <listing>  Apply a pack to your agent binding")
        print("  swap-brain <company> <pack> | backend <name>")
        print("  managed status|chat|run|resync|byok   Managed (hosted twin) agent")
        return 1


def cmd_chat(args) -> int:
    """Chat with a mesh agent BY NAME — it responds on its own inference backend."""
    import asyncio
    from adk.mesh_discovery import resolve_agent
    name = getattr(args, "agent", None)
    message = getattr(args, "message", None)
    if not name:
        print("usage: adk chat <agent-name> [message]   (see `adk agents ls`)")
        return 1

    async def _run() -> int:
        ref = await resolve_agent(name, refresh=True) if getattr(args, "refresh", False) else await resolve_agent(name)
        if ref is None:
            print(f"ERROR: no agent named '{name}' in the mesh. Try `adk agents ls`.")
            return 1
        if not ref.invoke_url:
            print(f"ERROR: agent '{ref.name}' has no invoke_url — can't reach it.")
            return 1
        tag = ref.model or ref.provider_hint or ref.chat_protocol
        print(f"  → {ref.name}  [{tag} @ {ref.invoke_url}]\n")
        if message:
            from adk.aitheros_chat import AitherOSChatError
            try:
                await _stream_to_agent(ref, message)
            except AitherOSChatError as exc:
                # One line and a non-zero exit: a queue runner (awrun kind=agent)
                # reads the exit code, and a turn with no reply must not count as done.
                import sys
                print(f"ERROR: {exc}", file=sys.stderr)
                return 1
            return 0
        # interactive loop
        while True:
            try:
                msg = input("You: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if msg in ("", "exit", "quit", ":q"):
                return 0
            print(f"{ref.name}: ", end="", flush=True)
            await _stream_to_agent(ref, msg)

    return asyncio.run(_run())


def cmd_invoke(args) -> int:
    """Invoke a TOOL (skill) on a mesh agent over signed A2A — command & control.

    The remote agent runs the tool on ITS side and returns the result. The call
    is Ed25519-signed; the remote only runs tools it has opted in via
    `expose_to_a2a=True`, and only if our key is trusted
    (AITHER_A2A_TRUSTED_KEYS / AITHER_A2A_REQUIRE_TRUST on the peer).
    """
    import asyncio
    import json as _json
    from adk.a2a_client import invoke_skill

    name = getattr(args, "agent", None)
    skill = getattr(args, "skill", None)
    if not name or not skill:
        print("usage: adk invoke <agent-name> <skill> [--arg k=v ...]   (see `adk agents ls`)")
        return 1

    # Parse --arg k=v pairs. Values are JSON-parsed when possible (so numbers /
    # bools / lists pass through typed), else kept as strings.
    call_args: dict = {}
    for pair in (getattr(args, "arg", None) or []):
        if "=" not in pair:
            print(f"ERROR: --arg must be k=v, got '{pair}'")
            return 1
        k, v = pair.split("=", 1)
        try:
            call_args[k] = _json.loads(v)
        except Exception:
            call_args[k] = v

    this_agent = getattr(args, "as_agent", None) or os.environ.get(
        "AITHER_AGENT_NAME", "adk-client")

    async def _run() -> int:
        result = await invoke_skill(name, skill, call_args, this_agent_name=this_agent)
        if isinstance(result, dict) and result.get("error"):
            print(f"ERROR ({result.get('error')}): {result.get('message', result)}")
            if result.get("code") is not None:
                print(f"  rpc code: {result['code']}")
            return 1
        output = result.get("output") if isinstance(result, dict) else result
        print(_json.dumps(output, indent=2, default=str))
        return 0

    return asyncio.run(_run())


def cmd_aeon(args):
    """Interactive multi-agent group chat."""
    import asyncio

    async def _aeon():
        from adk.aeon import AeonSession

        preset = args.preset or "balanced"
        custom_agents = args.agents.split(",") if args.agents else None
        rounds = args.rounds or 1
        synthesize = not args.no_synthesize

        participants = custom_agents
        if custom_agents:
            # Ensure orchestrator is present
            if "aither" not in custom_agents:
                custom_agents.append("aither")

        session = AeonSession(
            participants=participants,
            preset=preset,
            rounds=rounds,
            synthesize=synthesize,
        )

        # ANSI colors for agent names
        colors = [
            "\033[96m",   # cyan
            "\033[93m",   # yellow
            "\033[95m",   # magenta
            "\033[92m",   # green
            "\033[94m",   # blue
            "\033[91m",   # red
        ]
        reset = "\033[0m"
        bold = "\033[1m"

        agent_colors = {}
        for i, name in enumerate(session.participants):
            agent_colors[name] = colors[i % len(colors)]

        names = ", ".join(session.participants)
        print(f"\n  Aeon Group Chat — [{preset}] {names}")
        print(f"  Session: {session.session_id}")
        print(f"  Rounds: {rounds} | Synthesize: {synthesize}")
        print("  Type 'quit' to exit, 'reset' to start a new session.\n")

        while True:
            try:
                user_input = input(f"  {bold}you>{reset} ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n  Bye!")
                break

            if not user_input:
                continue
            if user_input.lower() in ("quit", "exit"):
                print("  Bye!")
                break
            if user_input.lower() == "reset":
                session.reset()
                # Re-assign colors
                for i, name in enumerate(session.participants):
                    agent_colors[name] = colors[i % len(colors)]
                print(f"  New session: {session.session_id}\n")
                continue

            response = await session.chat(user_input)

            print()
            for msg in response.messages:
                color = agent_colors.get(msg.agent, "")
                content = _strip_think_tags(msg.content)
                print(f"  {color}[{msg.agent}]{reset} {content}")
                print()

            if response.synthesis:
                color = agent_colors.get(response.synthesis.agent, colors[0])
                content = _strip_think_tags(response.synthesis.content)
                print(f"  {color}{bold}[{response.synthesis.agent} - synthesis]{reset} {content}")
                print()

            print(f"  --- round {response.round_number} | {response.total_tokens} tokens | {response.total_latency_ms:.0f}ms ---\n")

        return 0

    return asyncio.run(_aeon())


def _deploy_agent_docker(project_dir: Path, agent_name: str, args) -> int:
    """Build and run a local ADK agent container without requiring cloud API keys."""
    import shlex
    import shutil
    import subprocess as _sp

    slug = re.sub(r"[^a-z0-9._-]", "-", agent_name.lower().strip()).strip(".-") or "adk-agent"
    image_tag = f"{slug}:local"
    container_name = f"adk-{slug}"
    dry_run = bool(getattr(args, "dry_run", False))

    port = getattr(args, "port", None)
    if not port:
        config_file = project_dir / "config.yaml"
        if config_file.exists():
            try:
                import yaml

                cfg = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
                if isinstance(cfg, dict) and cfg.get("port"):
                    port = int(cfg["port"])
            except Exception:
                pass
    port = int(port or 8080)

    dockerfile = project_dir / "Dockerfile"
    generated_dockerfile = False
    if not dockerfile.exists():
        if (project_dir / "app.py").exists():
            cmd_json = json.dumps(["uvicorn", "app:app", "--host", "0.0.0.0", "--port", str(port)])
            deps = "fastapi uvicorn[standard] pydantic"
        elif (project_dir / "serve.py").exists():
            cmd_json = json.dumps(["python", "serve.py"])
            deps = ""
        else:
            cmd_json = json.dumps(["adk", "run", "--host", "0.0.0.0", "--port", str(port)])
            deps = ""

        req_line = (
            "COPY requirements.txt .\nRUN pip install --no-cache-dir -r requirements.txt\n"
            if (project_dir / "requirements.txt").exists()
            else f"RUN pip install --no-cache-dir awdk {deps}\n".rstrip() + "\n"
        )
        dockerfile_body = (
            "FROM python:3.12-slim\n"
            "WORKDIR /app\n"
            f"{req_line}"
            "COPY . .\n"
            f"EXPOSE {port}\n"
            f"CMD {cmd_json}\n"
        )
        if dry_run:
            print(f"  [DRY] Would generate {dockerfile}")
        else:
            dockerfile.write_text(dockerfile_body, encoding="utf-8")
            generated_dockerfile = True
            print(f"  📄 Generated {dockerfile}")

    _forward_env_keys = (
        "AITHER_LLM_BACKEND",
        "AITHER_LLM_BASE_URL",
        "AITHER_MODEL",
        "AITHER_LOCAL_BRIDGE_URL",
        "AITHER_GOOGLE_AI_PLAN_CLIENT_ID",
        "AITHER_GOOGLE_AI_PLAN_CLIENT_SECRET",
        "AITHER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "DEEPSEEK_API_KEY",
        "MOONSHOT_API_KEY",
    )
    env_args: list[str] = []
    for env_key in _forward_env_keys:
        if os.environ.get(env_key, "").strip():
            # Pass key name only (-e KEY) so Docker inherits from host env without
            # exposing secret values in --dry-run output or process argv.
            env_args += ["-e", env_key]

    build_cmd = ["docker", "build", "-t", image_tag, str(project_dir)]
    run_cmd = [
        "docker", "run", "-d",
        "--name", container_name,
        "--restart", "unless-stopped",
        "--add-host=host.docker.internal:host-gateway",
        "-p", f"{port}:{port}",
        *env_args,
        image_tag,
    ]

    print(f"  Target:    docker (local, no AITHER_API_KEY required)")
    print(f"  Agent:     {agent_name}")
    print(f"  Image:     {image_tag}")
    print(f"  Container: {container_name} (port {port})")

    if dry_run:
        print(f"  [DRY] Would run: {shlex.join(build_cmd)}")
        print(f"  [DRY] Would run: {shlex.join(run_cmd)}")
        return 0

    if not shutil.which("docker"):
        print("❌ Docker not found on PATH. Install Docker to use --target docker.")
        return 1

    print("  🔨 Building Docker image...")
    build_res = _sp.run(build_cmd)
    if build_res.returncode != 0:
        print(f"❌ docker build failed (exit {build_res.returncode}).")
        return 1

    _sp.run(["docker", "rm", "-f", container_name], capture_output=True)
    print("  🚀 Starting container...")
    run_res = _sp.run(run_cmd)
    if run_res.returncode != 0:
        print(f"❌ docker run failed (exit {run_res.returncode}).")
        return 1

    print(f"\n✅ Agent '{agent_name}' running in Docker!")
    print(f"   Container: {container_name}")
    print(f"   URL:       http://127.0.0.1:{port}")
    if generated_dockerfile:
        print(f"   Dockerfile: {dockerfile}")
    return 0


def cmd_deploy(args):
    """Package and deploy an agent locally (--target docker) or to AitherOS via the gateway."""
    import asyncio
    import json as _json
    import tempfile
    import zipfile

    async def _deploy():
        project_dir = Path(args.directory or ".").resolve()
        target = (getattr(args, "target", None) or "gateway").strip().lower()
        print(f"📦 Deploying agent from {project_dir}\n")

        # Validate project
        agent_file = project_dir / "agent.py"
        config_file = project_dir / "config.yaml"
        has_local_entry = any(
            (project_dir / fname).exists()
            for fname in ("agent.py", "app.py", "serve.py", "Dockerfile")
        )
        if target == "docker":
            if not has_local_entry:
                print(
                    "❌ No agent.py, app.py, serve.py, or Dockerfile found. "
                    "Run 'adk init' or 'adk create-app' first."
                )
                return 1
        elif not agent_file.exists():
            print("❌ No agent.py found. Run 'adk init' first.")
            return 1

        # Read agent name from config or args
        agent_name = args.name
        if not agent_name and config_file.exists():
            try:
                import yaml
                cfg = yaml.safe_load(config_file.read_text()) or {}
                agent_name = cfg.get("identity", "my-agent") if isinstance(cfg, dict) else project_dir.name
            except Exception:
                agent_name = project_dir.name

        if not agent_name:
            agent_name = project_dir.name

        # Local Docker target never requires an Aitherium cloud API key.
        if target == "docker":
            return _deploy_agent_docker(project_dir, agent_name, args)

        # Other local/self-managed targets do not require a gateway API key either.
        if target in ("kubernetes", "systemd"):
            print(f"  Target: {target} (local/self-hosted — no AITHER_API_KEY required)")
            print(f"  Agent:  {agent_name}")
            print(f"  Source: {project_dir}")
            print(f"\nNext: run `adk deploy agent --target docker -d {project_dir}` to build a local image,")
            print(f"or deploy {project_dir} with your {target} manifest/service unit.")
            return 0

        # Gateway / cloud targets require an Aitherium API key.
        api_key = args.api_key or os.environ.get("AITHER_API_KEY", "")
        if not api_key:
            # Try saved config
            config_path = Path.home() / ".aither" / "config.json"
            if config_path.exists():
                try:
                    saved = _json.loads(config_path.read_text())
                    api_key = saved.get("api_key", "")
                except Exception:
                    pass
        if not api_key:
            print("❌ No API key. Run 'adk login' first (or pass --api-key / set AITHER_API_KEY).")
            return 1

        print(f"  Agent: {agent_name}")

        # Package the project into a zip
        print("  📁 Packaging project...")
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp_path = tmp.name
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in project_dir.rglob("*"):
                if f.is_file() and not any(
                    part.startswith(".") or part == "__pycache__"
                    for part in f.relative_to(project_dir).parts
                ):
                    zf.write(f, f.relative_to(project_dir))

        zip_size = os.path.getsize(tmp_path)
        print(f"  📦 Package size: {zip_size / 1024:.1f} KB")

        # Register agent with gateway
        print("  🚀 Registering with gateway...")
        try:
            import httpx
            gateway = args.gateway or "https://gateway.aitherium.com"
            async with httpx.AsyncClient(timeout=30.0) as client:
                # Register agent metadata
                resp = await client.post(
                    f"{gateway}/v1/agents/register",
                    json={
                        "agent_name": agent_name,
                        "capabilities": args.capabilities.split(",") if args.capabilities else ["chat"],
                        "description": args.description or f"ADK agent: {agent_name}",
                        "version": args.version or "0.1.0",
                    },
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                )
                if resp.status_code in (200, 201):
                    data = resp.json()
                    agent_id = data.get("agent_id", "unknown")
                    print(f"  ✅ Registered: {agent_id}")
                else:
                    error = resp.json() if resp.headers.get(
                        "content-type", ""
                    ).startswith("application/json") else {"error": resp.text}
                    print(f"  ❌ Registration failed: {error}")
                    return 1

                # Upload package (deploy endpoint)
                print("  📤 Uploading package...")
                with open(tmp_path, "rb") as zf:
                    resp = await client.post(
                        f"{gateway}/v1/agents/{agent_id}/deploy",
                        content=zf.read(),
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/zip",
                            "X-Agent-Name": agent_name,
                        },
                    )
                    if resp.status_code in (200, 201):
                        print("  ✅ Deployed successfully!")
                    elif resp.status_code == 404:
                        print("  ⚠️  Deploy endpoint not yet available on gateway.")
                        print("     Agent registered but code deployment coming soon.")
                    else:
                        print(f"  ⚠️  Deploy returned {resp.status_code}: {resp.text[:200]}")

        except Exception as e:
            print(f"  ❌ Error: {e}")
            return 1
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass

        print(f"\n✅ Agent '{agent_name}' deployed to AitherOS!")
        return 0

    return asyncio.run(_deploy())


def _onboard_agent(agent_name: str, tenant_slug: str, args) -> int:
    """Register a running agent with the portal fleet.

    Usage: adk onboard --agent myapp --tenant customer-acme

    Steps:
        1. Detect running agent on localhost (check /health)
        2. Read agent identity from ~/.aither/agents.json
        3. Register with portal via FederationLiteClient.upsert_agents()
        4. Configure inference (if not already done)
        5. Print fleet dashboard URL
    """
    import asyncio

    async def _do_onboard():
        from adk.config import load_saved_config
        saved = load_saved_config()
        api_key = getattr(args, 'api_key', None) or saved.get("api_key", "") or os.environ.get("AITHER_API_KEY", "")

        if not tenant_slug:
            ts = saved.get("tenant_id", "") or saved.get("tenant_slug", "")
        else:
            ts = tenant_slug

        if not api_key:
            print("  No API key. Run 'adk login' first.")
            return 1

        print()
        print(f"  Onboarding agent: {agent_name}")
        print(f"  Tenant: {ts or '(not set)'}")
        print()

        # 1. Check if agent is running
        agent_url = "http://localhost:8080"
        from adk.agent_registry import get_local_agent
        local_entry = get_local_agent(agent_name)
        if local_entry:
            agent_url = local_entry.get("url", agent_url)
            print(f"  [OK] Found in local registry: {agent_url}")
        else:
            print("  [..] Not in local registry, checking localhost:8080...")

        import httpx
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(f"{agent_url}/api/health")
                if resp.status_code < 300:
                    print(f"  [OK] Agent healthy at {agent_url}")
                else:
                    print(f"  [!!] Agent returned {resp.status_code}")
        except Exception:
            print(f"  [!!] Agent not reachable at {agent_url}")
            print(f"       Start it first: adk run --identity {agent_name}")
            return 1

        # 2. Read instance ID
        instance_id = ""
        if local_entry:
            instance_id = local_entry.get("instance_id", "")
        if not instance_id:
            home = Path.home()
            iid_file = home / ".aither" / "agents" / agent_name / ".aither" / "instance_id"
            if iid_file.exists():
                instance_id = iid_file.read_text(encoding="utf-8").strip()

        # 3. Register with portal
        portal_url = saved.get("portal_url", "") or os.environ.get(
            "AITHER_PORTAL_URL", "https://api.aitherium.com"
        )
        invoke_url = os.environ.get("AITHER_INVOKE_URL", agent_url)

        # The fleet receiver is Genesis /v1/agent/fleet/register behind the portal's
        # allowlisted /api/genesis proxy (the same door `adk deploy` uses). The old path
        # (FederationLite /v1/agents/upsert-batch, then /v1/agents/upsert) exists on no
        # service, and the fallback printed "[OK]" without looking at the status code.
        reg_url = f"{portal_url.rstrip('/')}/api/genesis/v1/agent/fleet/register"
        body = {"name": agent_name, "invoke_url": invoke_url, "reach": "public",
                "agent_type": "adk-agent", "instance_id": instance_id,
                "tenant_id": ts, "status": "online"}
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                rr = await client.post(
                    reg_url, json=body,
                    headers={"Authorization": f"Bearer {api_key}",
                             "Content-Type": "application/json"})
            if rr.status_code < 300:
                print("  [OK] Registered with portal fleet")
            else:
                print(f"  [!!] Portal registration rejected: HTTP {rr.status_code} "
                      f"{rr.text[:200]}")
        except (httpx.HTTPError, OSError) as e2:
            print(f"  [!!] Portal registration failed: {e2}")

        # 4. Print fleet URL
        print()
        print("  Fleet dashboard: https://api.aitherium.com/portal/fleet")
        if instance_id:
            print(f"  Instance ID:     {instance_id}")
        print()
        return 0

    return asyncio.run(_do_onboard())


def _onboard_webgpu(args) -> int:
    """Self-bootstrap onto in-browser (WebGPU) inference — no server model.

    The local GUI runs the model entirely in the visitor's browser on their GPU
    (zero server compute, no API cost, private). This sets the on-device-capable UI
    pack as the default and records the choice, then points the user at `adk up`.
    """
    saved_path = None
    try:
        saved_path = save_saved_config({"agent_ui": "llamacpp", "inference_mode": "webgpu"})
    except Exception as e:  # noqa: BLE001 — config write is best-effort; still print guidance
        print(f"  [!] could not persist config ({e}); the GUI still defaults to on-device.")

    print()
    print("  ON-DEVICE (WebGPU) SETUP")
    print("  ────────────────────────")
    print()
    print("  This agent runs inference IN THE BROWSER on the user's GPU — no server")
    print("  model, no API cost, and nothing leaves the machine.")
    print()
    print("  - Default model: Gemma-4-E2B (small QAT model, ~900 MB, cached after first load)")
    print("  - Needs a WebGPU browser (Chrome or Edge).")
    if saved_path:
        print(f"  - Saved: agent_ui=llamacpp, inference_mode=webgpu  ({saved_path})")
    print()
    print("  NEXT:")
    print("    adk up        # open the console; the '(WebGPU) On-device' backend is the default")
    print()
    print("  (Want a server model instead? run:  adk onboard --quick)")
    return 0


def _onboard_quick(args) -> int:
    """One-command onboarding chain: inference -> pack -> enroll.

    Runs synchronously at top level. Each reused cmd_* helper manages its own
    event loop, so this must NOT be called from within a running loop.
    """
    import json as _json
    from pathlib import Path

    # Resolve api_key the same way the interactive scan does.
    api_key = getattr(args, "api_key", "") or os.environ.get("AITHER_API_KEY", "")
    if not api_key:
        config_path = Path.home() / ".aither" / "config.json"
        if config_path.exists():
            try:
                cfg = _json.loads(config_path.read_text(encoding="utf-8"))
                api_key = cfg.get("api_key", "")
            except Exception:
                pass

    pack_name = getattr(args, "pack", "openclaw") or "openclaw"

    print()
    print("  QUICK SETUP")
    print("  ───────────")
    print()

    # Step 1: inference (skip if a cloud key is already configured)
    if not api_key:
        print("  [1/3] Setting up local inference backend...")

        class QuickstartArgs:
            backend = "auto"
            port = 8209
            dry_run = False
            model = None
            api_key = ""

        if cmd_quickstart_local(QuickstartArgs()) != 0:
            print()
            print("  ERROR: Inference setup failed")
            print("  You can retry with: adk quickstart-local")
            return 1
    else:
        print("  [1/3] Cloud API key already configured, skipping local inference")

    # Step 2: install the default pack (non-fatal on failure)
    print()
    print("  [2/3] Installing agent pack...")

    class InstallArgs:
        target = f"pack:{pack_name}"

    if cmd_install(InstallArgs()) != 0:
        print()
        print("  WARNING: Pack installation failed (continuing anyway)")
        print(f"  You can retry with: adk install pack:{pack_name}")

    # Step 3: enroll (best-effort — never blocks onboarding)
    print()
    print("  [3/3] Enrolling with control plane...")

    class EnrollArgs:
        portal = None
        genesis = None
        no_heartbeat = False
        force = False

    enrollment_success = False
    try:
        if cmd_enroll(EnrollArgs()) != 0:
            print()
            print("  WARNING: Enrollment failed (optional, you can retry later)")
            print("  You can retry with: adk enroll --force")
        else:
            enrollment_success = True
    except Exception as e:
        print()
        print(f"  WARNING: Enrollment error: {e} (optional, continuing)")

    # Step 4: Start MicroScheduler heartbeat (so personal agent appears in Fleet)
    if enrollment_success:
        try:
            from adk.microscheduler_heartbeat import start_heartbeat_threaded

            agent_id = start_heartbeat_threaded()

            print()
            print("  [4/3] Starting agent fleet registration...")
            print(f"      Agent ID: {agent_id}")
            print("      Status: Registering with fleet (visible in Portal → Fleet → Live)")
        except Exception as e:
            print()
            print(f"  NOTE: Fleet registration skipped: {e}")

    print()
    print("=" * 60)
    print("  Onboarding Complete!")
    print("=" * 60)
    print()
    print(f"  Pack installed: {pack_name}")
    print("  Next steps:")
    print(f"    adk run --agents {pack_name}      Run this agent")
    print(f"    adk serve --agents {pack_name}    Serve as web service")
    print()
    return 0


def _onboard_bot(args) -> int:
    """Self-setup onboarding wizard for declarative Gemini-style and OpenAI-style bots."""
    from types import SimpleNamespace

    gem = bool(getattr(args, "gemini_bot", False))
    oai = bool(getattr(args, "openai_bot", False))
    style_arg = getattr(args, "style", None)

    if gem and oai:
        print("error: --gemini-bot and --openai-bot cannot be combined.", file=sys.stderr)
        return 2
    if gem and style_arg and style_arg != "gemini":
        print(
            f"error: --gemini-bot conflicts with --style {style_arg!r}.",
            file=sys.stderr,
        )
        return 2
    if oai and style_arg and style_arg != "openai":
        print(
            f"error: --openai-bot conflicts with --style {style_arg!r}.",
            file=sys.stderr,
        )
        return 2

    style = "gemini" if gem else ("openai" if oai else (style_arg or ""))
    non_interactive = bool(getattr(args, "non_interactive", False))
    backend_arg = getattr(args, "backend", None)
    backend = str(backend_arg).strip() if backend_arg else ("auto" if non_interactive else "")
    api_key = (
        getattr(args, "provider_key", None)
        or getattr(args, "api_key", None)
        or ""
    )

    from adk.bots.onboard import run_bot_onboard

    try:
        res = run_bot_onboard(
            name=getattr(args, "name", None) or "",
            style=style,
            target_dir=getattr(args, "bot_dir", None),
            backend=backend,
            model=getattr(args, "model", None) or "",
            instructions=getattr(args, "instructions", None) or "",
            description=getattr(args, "description", None) or "",
            api_key=api_key,
            non_interactive=non_interactive,
            overwrite=bool(getattr(args, "overwrite", False)),
            model_sha256=getattr(args, "model_sha256", None),
            shared_ro_mmap=bool(getattr(args, "shared_ro_mmap", False)),
            target_surface=getattr(args, "target_surface", None) or "standard",
        )
    except (ValueError, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Configured {res['style']} bot '{res['bot_id']}' at {res['bot_dir']}")
    print(f"  backend={res['backend']}  model={res['model']}")
    if res.get("key_saved") and res.get("keys_path"):
        print(f"  BYOK key stored in {res['keys_path']} (not in bot.yaml)")
    val = res.get("validation")
    if val is not None and not val.ok:
        for finding in val.findings:
            print(f"  {finding}", file=sys.stderr)
        return 1

    if getattr(args, "discord", False):
        from adk.onboard_discord import onboard_discord

        return onboard_discord(
            SimpleNamespace(
                bot_dir=res["bot_dir"],
                token=getattr(args, "token", None),
                identity=res["bot_id"],
                tools_module=getattr(args, "tools_module", None),
                pack=None,
                skip_pack_install=True,
                run=bool(getattr(args, "run", False)),
                dry_run=bool(getattr(args, "dry_run", False)),
            )
        )

    print(f"  Next: adk bot dev {res['bot_dir']}")
    return 0


def cmd_onboard(args):
    """Interactive onboarding — detect products, configure, integrate."""
    import asyncio
    import json as _json

    agent_name = getattr(args, 'agent', None) or ''
    tenant_slug = getattr(args, 'tenant', None) or os.environ.get('AITHER_TENANT_SLUG', '')

    # ── Bot mode: self-setup wizard for Gemini-style / OpenAI-style bots ──
    if (
        getattr(args, 'bot', False)
        or getattr(args, 'gemini_bot', False)
        or getattr(args, 'openai_bot', False)
    ):
        return _onboard_bot(args)

    # ── Agent fleet registration mode ─────────────────────────────────
    if agent_name:
        return _onboard_agent(agent_name, tenant_slug, args)

    # ── Quick mode: one-command chain ─────────────────────────────────
    # Runs at TOP LEVEL, not inside the async _onboard() below: the reused
    # cmd_* helpers call asyncio.run() internally (e.g. cmd_enroll), which
    # would raise "cannot be called from a running event loop" if nested.
    if getattr(args, 'quick', False):
        return _onboard_quick(args)

    # ── WebGPU mode: self-bootstrap onto in-browser inference (no server model) ──
    if getattr(args, 'webgpu', False):
        return _onboard_webgpu(args)

    # ── Discord mode: automated onboarding — deploy the agent as a Discord bot ──
    if getattr(args, 'discord', False):
        from adk.onboard_discord import onboard_discord
        return onboard_discord(args)

    async def _onboard():
        # Inline ProductDetector (no AitherOS lib dependency)
        from pathlib import Path
        import shutil

        home = Path.home()
        aither_dir = home / ".aither"
        openclaw_dir = home / ".openclaw"

        # If tenant provided, write it to config immediately
        if tenant_slug:
            aither_dir.mkdir(parents=True, exist_ok=True)
            config_path = aither_dir / "config.json"
            existing = {}
            if config_path.exists():
                try:
                    existing = _json.loads(config_path.read_text(encoding="utf-8"))
                except Exception:
                    pass
            existing["tenant_slug"] = tenant_slug
            existing["tenant_id"] = f"tnt_{tenant_slug.replace('-', '_')}"
            config_path.write_text(_json.dumps(existing, indent=2), encoding="utf-8")

        print()
        print("  AitherOS Onboarding")
        print("  ===================")
        print()

        # ── 1. Detect products ────────────────────────────────
        print("  SCANNING ENVIRONMENT")
        print("  ────────────────────")

        products = []

        # ADK
        aither_bin = shutil.which("aither")
        if aither_bin:
            products.append("awdk")
            print("  [OK] AitherADK — installed")
        else:
            print("  [--] AitherADK — not found (you're running it though!)")

        # Config
        config = {}
        config_path = aither_dir / "config.json"
        if config_path.exists():
            try:
                config = _json.loads(config_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        api_key = args.api_key or os.environ.get("AITHER_API_KEY", "")
        if not api_key:
            api_key = config.get("api_key", "")

        if api_key:
            print(f"  [OK] API key: {_key_hint(api_key)}")
        else:
            print("  [--] No API key — run 'aither register' for cloud access")

        # llama.cpp
        llamacpp_bin = shutil.which("llama-server")
        if llamacpp_bin:
            products.append("llamacpp")
            print("  [OK] llama.cpp — installed")

        # vLLM (check via import or docker)
        try:
            import importlib.util
            if importlib.util.find_spec("vllm"):
                products.append("vllm")
                print("  [OK] vLLM — installed (Python)")
        except (ImportError, ModuleNotFoundError):
            pass

        # OpenClaw
        openclaw_detected = openclaw_dir.exists()
        if openclaw_detected:
            products.append("openclaw")
            oc_config = {}
            oc_config_path = openclaw_dir / "openclaw.json"
            if oc_config_path.exists():
                try:
                    oc_config = _json.loads(oc_config_path.read_text(encoding="utf-8"))
                except Exception:
                    pass

            version = oc_config.get("version", "unknown")
            aither_integrated = any(
                "aither" in k.lower()
                for k in oc_config.get("mcpServers", {})
            )

            if aither_integrated:
                print(f"  [OK] OpenClaw v{version} — integrated with AitherOS")
            else:
                print(f"  [!!] OpenClaw v{version} — detected but NOT integrated")
                print("       Run 'adk integrate openclaw' to connect agent fleets")

        # GPU
        gpu_name = ""
        try:
            import subprocess
            result = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0 and result.stdout.strip():
                lines = [line.strip() for line in result.stdout.strip().splitlines() if line.strip()]
                if len(lines) > 1:
                    # Multi-GPU: show all, highlight best
                    best_vram = 0
                    total_vram = 0
                    for i, line in enumerate(lines):
                        parts = [p.strip() for p in line.split(",")]
                        g_name = parts[0] if parts else "GPU"
                        g_vram = float(parts[1]) / 1024 if len(parts) > 1 else 0
                        total_vram += g_vram
                        if g_vram > best_vram:
                            best_vram = g_vram
                            gpu_name = g_name
                        print(f"  [OK] GPU {i}: {g_name} ({g_vram:.0f}GB VRAM)")
                    print(f"  [OK] Total VRAM: {total_vram:.0f}GB across {len(lines)} GPUs")
                else:
                    parts = [p.strip() for p in lines[0].split(",")]
                    gpu_name = parts[0].strip()
                    vram = float(parts[1].strip()) / 1024 if len(parts) > 1 else 0
                    print(f"  [OK] GPU: {gpu_name} ({vram:.0f}GB VRAM)")
        except Exception:
            print("  [--] No NVIDIA GPU detected")

        # ── 2. Onboarding plan ────────────────────────────────
        print()
        print("  ONBOARDING PLAN")
        print("  ───────────────")

        step_num = 1

        if not api_key:
            print(f"  {step_num}. Register for Aitherium (free)")
            print("     -> aither register")
            step_num += 1

        if not llamacpp_bin and not gpu_name:
            print(f"  {step_num}. Set up inference backend")
            print("     -> Local llama.cpp: adk setup llamacpp")
            print("     -> Or use cloud: aither register")
            step_num += 1

        if openclaw_detected and not aither_integrated:
            print(f"  {step_num}. Connect OpenClaw to AitherOS agent fleet")
            print("     -> adk integrate openclaw")
            step_num += 1

        print(f"  {step_num}. Create your first agent")
        print("     -> aither init my-agent && cd my-agent && aither run")
        step_num += 1

        if api_key:
            print(f"  {step_num}. Publish to the Aitherium marketplace (optional)")
            print("     -> aither publish")
            step_num += 1

        # ── 3. Auto-configure IDE MCP servers ────────────────
        print()
        print("  CONFIGURING MCP SERVERS")
        print("  ───────────────────────")

        from adk.mcp_entries import (
            API_KEY_ENV,
            HOSTED_MCP_URL,
            awnode_entry,
            hosted_entry,
            is_broken_entry,
        )

        mcp_configured = []
        local_node = awnode_entry()

        def _merge_servers(target: Path, key: str, servers: dict, label: str) -> bool:
            """Merge ``servers`` into ``target[key]``; repair entries an older awdk broke."""
            try:
                existing = {}
                if target.exists():
                    existing = _json.loads(target.read_text(encoding="utf-8") or "{}")
                current = existing.setdefault(key, {})
                changed = []
                for name, entry in servers.items():
                    if name not in current or is_broken_entry(current[name]):
                        current[name] = entry
                        changed.append(name)
                if changed:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(_json.dumps(existing, indent=2), encoding="utf-8")
                    print(f"  [OK] {label} — {', '.join(changed)} written to {target}")
                else:
                    print(f"  [OK] {label} — AitherOS MCP already configured")
                return True
            except Exception as e:
                print(f"  [!!] {label} — failed: {e}")
                return False

        def _servers_for(client: str) -> dict:
            servers = {"aitheros": hosted_entry(client)}
            if local_node:
                servers["awnode"] = local_node
            return servers

        # Claude Code — .mcp.json in the PROJECT ROOT (CWD); Claude Code reads it there.
        if _merge_servers(Path.cwd() / ".mcp.json", "mcpServers",
                          _servers_for("claude-code"), "Claude Code (project)"):
            mcp_configured.append("claude-code")

        # Cursor — ~/.cursor/mcp.json
        cursor_dir = home / ".cursor"
        if cursor_dir.exists():
            if _merge_servers(cursor_dir / "mcp.json", "mcpServers",
                              _servers_for("cursor"), "Cursor"):
                mcp_configured.append("cursor")
        else:
            print("  [--] Cursor — not detected (~/.cursor/ not found)")

        # OpenClaw
        if openclaw_detected and not aither_integrated:
            oc_config_path = openclaw_dir / "openclaw.json"
            if oc_config_path.exists() and _merge_servers(
                    oc_config_path, "mcpServers", _servers_for("openclaw"), "OpenClaw"):
                mcp_configured.append("openclaw")
        elif openclaw_detected and aither_integrated:
            print("  [OK] OpenClaw — already integrated")
            mcp_configured.append("openclaw")

        # VS Code — .vscode/mcp.json in the current dir
        if (Path.cwd() / ".vscode").exists():
            if _merge_servers(Path.cwd() / ".vscode" / "mcp.json", "servers",
                              _servers_for("vscode"), "VS Code"):
                mcp_configured.append("vscode")

        if not mcp_configured:
            print("  [--] No IDE detected — configure manually:")
            print(f"       MCP server URL: {HOSTED_MCP_URL}  (streamable HTTP)")
        if not os.environ.get(API_KEY_ENV):
            print(f"  [!!] The MCP entry reads your key from ${API_KEY_ENV}; set it in your")
            print("       shell profile (the key itself is never written into these files).")

        # ── 4. Quick actions ──────────────────────────────────
        print()
        print("  QUICK ACTIONS")
        print("  ─────────────")
        print("  aither register        — Create account + get API key")
        print("  aither connect         — Detect backends + test cloud")
        print("  aither init <name>     — Scaffold new agent project")
        print("  adk integrate       — Connect external tools (OpenClaw, etc.)")
        print("  aither publish         — Submit agent to the Aitherium marketplace")
        print("  aither aeon            — Multi-agent group chat")
        print()

        # ── 4. Install other products ─────────────────────────
        print("  INSTALL OTHER PRODUCTS")
        print("  ──────────────────────")
        print("  pip install awdk          # CLI + SDK (this package)")
        print("  winget install Aitherium.Desktop # Native desktop app (Windows)")
        print("  brew install --cask aither-desktop  # Desktop (macOS)")
        print("  Chrome Web Store: Awconnect  # Browser extension")
        print()

        if openclaw_detected and not aither_integrated:
            print("  " + "=" * 50)
            print("  OPENCLAW DETECTED — Integration available!")
            print("  Run 'adk integrate openclaw' to connect:")
            print("    - 29 specialized AI agents")
            print("    - 100+ MCP tools (code, memory, search)")
            print("    - Swarm coding (11 agents in parallel)")
            print("    - Memory graph + knowledge base")
            print("  " + "=" * 50)
            print()

        return 0

    return asyncio.run(_onboard())


def _ensure_enroll_heartbeat(args) -> str:
    """Keep an enrolled machine beating after `adk enroll` exits. Returns one line.

    The heartbeat `adk enroll` starts lives in ITS event loop, which ends when the
    command does -- so a machine enrolled by the setup door (which never runs the
    daemon on a non-interactive box) read online for ten minutes and then offline
    for good. The per-user `python -m adk.node_beat` autostart (the one `adk pair`
    installs) keeps it beating, as the signed-in person or, when that sign-in
    lapses, as the device itself. Idempotent; never raises.
    """
    if getattr(args, "no_heartbeat", False):
        return "Heartbeat: off (--no-heartbeat)"
    if getattr(args, "no_autostart", False):
        return ("Heartbeat: this session only (--no-autostart) -- run "
                "`python -m adk.node_beat` or `adk up` to keep this machine online")
    try:
        from adk.node_beat import install_autostart

        auto = install_autostart()
    except Exception as exc:  # noqa: BLE001 - enrolment succeeded; say what failed
        auto = {"autostart": "failed", "detail": f"{type(exc).__name__}: {exc}"[:200]}
    how = auto.get("autostart", "failed")
    if how in ("failed", "unsupported"):
        return (f"Heartbeat: NOT kept running ({how}: {auto.get('detail', '')}) -- "
                "run `python -m adk.node_beat` or `adk up` or this machine goes offline")
    return f"Heartbeat: every 60s, kept running at login ({how})"


def _ensure_file_index(args) -> str:
    """The enrolled machine's files, indexed in Strata as its REGISTERED node id on a
    recurring job (awstorage files schedule). One line; never raises. Owner 2026-11-07."""
    from adk.file_index import install, summary_line

    return summary_line(install(args))


#: `adk enroll` exit code: signed in (and any invite accepted), but Identity did not
#: register this machine (refused -- 402 no plan, 403 quota -- unavailable after
#: retries, or the legacy hub only). Distinct from 1 so the setup page can say it
#: loudly and still finish the steps that do not need it (AitherZero 3266).
EXIT_NOT_REGISTERED = 4


def cmd_enroll(args) -> int:
    """Register this workstation with the control plane.

    Shows hardware info, available models, and enrollment status.
    Persists node_id to ~/.aither/node_auth.json for future heartbeats.
    """
    import asyncio

    try:
        portal_url = getattr(args, "portal", None) or os.environ.get(
            "AITHER_PORTAL_URL", "https://api.aitherium.com")
        genesis_url = getattr(args, "genesis", None) or os.environ.get("AITHER_GENESIS_URL", "http://localhost:8001")
        no_heartbeat = getattr(args, "no_heartbeat", False)
        no_link = getattr(args, "no_link", False)
        force = getattr(args, "force", False)
        inference_url = (getattr(args, "inference_url", None) or "auto").strip()
        if inference_url.lower() == "auto":
            inference_url = None
        node_class = default_node_class(getattr(args, "node_class", None))

        from adk.fleet_enroll import enroll_on_boot, _load_node_auth

        # FAIL CLOSED ON IDENTITY. `_extract_tenant_slug()` (fleet_enroll.py:217) falls back
        # to "personal" when ~/.aither/auth.json is absent, so an unauthenticated `adk enroll`
        # SUCCEEDED while binding the device to a tenant that is not yours. The endpoint then
        # never appears in your workspace and nothing says why — the operation reports success
        # and does the wrong thing, which is the fail-open shape this codebase keeps hitting.
        #
        # Onboarding a device is exactly when identity has to be certain. `--api-key` is the
        # non-interactive path, which is what a phone or a headless VM needs.
        from adk.fleet_enroll import _load_auth_config
        _auth = _load_auth_config()
        _has_identity = bool(
            _auth.get("tenant_slug")
            or (_auth.get("user") or {}).get("tenant_slug")
            or _auth.get("api_key")
            or _auth.get("token")
            # A device-flow `adk login` saves an access_token; when the account's
            # /me answer carried no tenant_slug, this check refused a person who
            # WAS signed in ("Not signed in") and the setup page registered nothing.
            # Identity derives the tenant from the bearer, never from this file.
            or _auth.get("access_token")
        )
        if not _has_identity and not os.environ.get("AITHER_NODE_TOKEN"):
            print("✗ Not signed in — refusing to enrol.")
            print()
            print("  Without an identity this device registers under the tenant 'personal'")
            print("  instead of your workspace, and it looks like it worked.")
            print()
            print("  Sign in first, then re-run:")
            print("    adk login                     # browser flow")
            print("    adk login --api-key <key>     # headless / phone / VM")
            print(f"    adk enroll --portal {portal_url}")
            print()
            return 1

        # An onboarding invite: join the organisation's mesh and enroll THIS device
        # under it first (peek -> human check -> accept -> device), then the ordinary
        # node enrollment below. A refusal, or "waiting for approval", stops here.
        invite = (getattr(args, "invite", None) or "").strip()
        if invite:
            from adk.invite_enroll import run_invite_enroll

            rc = run_invite_enroll(invite, label=getattr(args, "label", None) or "",
                                   assume_yes=bool(getattr(args, "yes", False)))
            if rc != 0:
                return rc
            print()

        # Check if already enrolled
        existing = _load_node_auth()
        if (existing.get("node_id") and not force
                and existing.get("mode") != "rich"
                and existing.get("enrolled_via") != "pairing-code"):
            # Registered with the legacy hub only (an Identity outage once fell
            # through to it): no device list shows this machine, and "Already
            # enrolled" was the answer forever after. Register it with Identity now.
            print(f"! {existing['node_id']} is registered with the legacy hub only, "
                  "not with Identity -- registering it now.")
            force = True
        if existing.get("node_id") and not force:
            node_id = existing["node_id"]
            print(f"✓ Already enrolled: {node_id}")
            print()
            print("Node details:")
            print(f"  Tenant: {existing.get('tenant_slug', 'unknown')}")
            print(f"  Hub: {existing.get('hub_url', 'unknown')}")
            print(f"  Mode: {existing.get('mode', 'legacy')}")
            print(f"  Class: {existing.get('node_class', 'laptop')}")
            print(f"  Inference: {existing.get('inference_kind', 'none')} "
                  f"{existing.get('inference_url') or '-'}")
            print(f"  {_ensure_enroll_heartbeat(args)}")
            print(f"  {_ensure_file_index(args)}")
            print()
            print("To re-enroll, use: adk enroll --force")
            return 0

        # Perform enrollment. AITHER_FLEET_ENROLL gates the boot-time path; an
        # operator typing `adk enroll` has already decided.
        os.environ.setdefault("AITHER_FLEET_ENROLL", "1")
        result = asyncio.run(enroll_on_boot(
            genesis_url=genesis_url,
            portal_url=portal_url,
            enable_heartbeat=not no_heartbeat,
            inference_url=inference_url,
            node_class=node_class,
            start_link=not no_link,
            force=force,
        ))

        if not result.get("enrolled"):
            if result.get("http_status"):
                # Identity ANSWERED — 402 subscription_required, 403
                # device_quota_exceeded, 401 — print exactly what it said.
                print(f"x Enrollment refused: HTTP {result['http_status']} "
                      f"from {result.get('url') or 'identity'}")
                print(result.get("body") or "(empty body)")
                return EXIT_NOT_REGISTERED
            error_detail = result.get("error", "unknown error")
            print(f"ERROR: Enrollment failed: {error_detail}")
            return EXIT_NOT_REGISTERED

        if result.get("mode") == "legacy":
            # Identity could not be reached; only the legacy hub took it. That
            # machine is in NO device list, so this is a failure, said as one --
            # the next `adk enroll` registers it with Identity (see above).
            why = result.get("identity_error") or "unreachable"
            print(f"x Not registered with Identity: {why}")
            print("  Registered with the legacy hub only, so this machine will not show")
            print("  in your workspace's devices. Check your connection and run")
            print("  `adk enroll` again.")
            return EXIT_NOT_REGISTERED

        # The registration that was actually SENT (already-enrolled re-runs carry
        # only the persisted fields).
        reg = result.get("registration") or {}

        # Format success response
        print("✓ Enrollment successful")
        print()
        print("Node Information:")
        print(f"  ID: {result.get('node_id', 'unknown')}")
        print(f"  Class: {result.get('node_class', node_class)}")
        if reg:
            print("  Hardware:")
            print(f"    CPU: {reg.get('cpu_count', 0)} cores")
            print(f"    RAM: {reg.get('ram_mb', 0)} MB")
            if reg.get("gpu_name"):
                print(f"    GPU: {reg['gpu_name']} ({reg.get('gpu_vram_mb', 0)} MB)")
            else:
                print("    GPU: none")
        models_str = ", ".join(reg.get("available_models", []))[:80]
        print(f"  Available Models: {models_str if models_str else 'none'}")
        inf_kind = result.get("inference_kind", "none")
        inf_url = result.get("inference_url") or ""
        if result.get("inference_ready"):
            print(f"  Inference: {inf_kind} at {inf_url} (ready)")
        elif inf_url:
            print(f"  Inference: {inf_url} did not answer /v1/models (not ready)")
        else:
            print("  Inference: none found (not ready) — start llama-server/awnode/"
                  "vLLM and re-run with --force, or pass --inference-url")
        print()
        print("Fleet Status:")
        print(f"  Workspace ID: {result.get('workspace_id', 'N/A')}")
        print(f"  Agents Upserted: {result.get('agents_upserted', 0)}")
        if result.get("public_url"):
            print(f"  Public URL: {result['public_url']}")
        print(f"  {_ensure_enroll_heartbeat(args)}")
        print(f"  {_ensure_file_index(args)}")
        # REACH, said plainly. "Enrolled" and "reachable from your browser" are
        # different states, and every prior version of this output conflated them.
        reach = result.get("reach_kind", "none")
        if no_link:
            print("  Reach: link disabled (--no-link) — WireGuard only")
        elif reach == "ws":
            print("  Reach: ws (reverse link attached)")
        else:
            print(f"  Reach: {reach}"
                  + (f" — {result['link_error']}" if result.get("link_error") else "")
                  + "\n         (the link attaches in the background; re-check with "
                    "`adk devices status`)")
        print()
        # Enrolled = this device has an identity, so turn on everything that
        # needs one: settings follow you (signed), Claude Code hooks installed.
        try:
            from adk.device_identity import configure_settings_sync
            from adk.fleet_enroll import enroll_base_url
            _rc, _line = configure_settings_sync(portal_url, enroll_base_url())
            print(_line)
        except Exception as _e:  # noqa: BLE001
            print(f"Settings sync: not configured ({_e})")
        print()
        print("See it in your fleet:  adk devices status")
        print(f"View in portal: {portal_url.rstrip('/')}/settings/connected-devices")
        print()
        return 0
    except Exception as e:
        print(f"ERROR: Enrollment failed: {e}")
        try:  # queued for the company app's support; uploaded by `adk tenant watch`
            from adk.support_report import report_exception
            report_exception("awdk.enroll", e, context="adk enroll failed")
        except Exception as _rep_err:  # noqa: BLE001 - reporting must never add a failure
            import logging as _logging
            _logging.getLogger("adk.cli").debug("enroll failure not queued: %s", _rep_err)
        return 1


def _find_cloudflared() -> str | None:
    """Locate the cloudflared binary, checking PATH + common install dirs."""
    import shutil
    cf = shutil.which("cloudflared")
    if cf:
        return cf
    candidates = [
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
        "/usr/local/bin/cloudflared",
        "/opt/homebrew/bin/cloudflared",
        os.path.expanduser("~/.cloudflared/cloudflared"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def _cloudflared_install_hint() -> str:
    if sys.platform == "win32":
        return "  winget install --id Cloudflare.cloudflared"
    if sys.platform == "darwin":
        return "  brew install cloudflared"
    return ("  curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/"
            "download/cloudflared-linux-amd64 -o /usr/local/bin/cloudflared && "
            "chmod +x /usr/local/bin/cloudflared")


def _cloudflared_asset() -> str | None:
    """Map this platform to the cloudflared GitHub release asset name."""
    import platform as _plat
    sysname = _plat.system()
    mach = _plat.machine().lower()
    if sysname == "Windows":
        if mach in ("x86", "i386", "i686"):
            return "cloudflared-windows-386.exe"
        return "cloudflared-windows-amd64.exe"
    if sysname == "Linux":
        if mach in ("aarch64", "arm64"):
            return "cloudflared-linux-arm64"
        if mach in ("armv7l", "armv6l", "arm"):
            return "cloudflared-linux-arm"
        return "cloudflared-linux-amd64"
    if sysname == "Darwin":
        if mach in ("arm64", "aarch64"):
            return "cloudflared-darwin-arm64.tgz"
        return "cloudflared-darwin-amd64.tgz"
    return None


def _parse_cloudflared_checksums(body: str) -> dict:
    """Parse 'cloudflared-...: <sha256>' pairs from a cloudflared release body.

    cloudflared publishes checksums as colon-separated lines inside a markdown code
    block (NOT the space-separated ``checksums.sha256`` format the shell binary uses),
    so this is deliberately its own parser.
    """
    out: dict[str, str] = {}
    hexset = set("0123456789abcdefABCDEF")
    for line in (body or "").splitlines():
        s = line.strip().strip("`").strip()
        if ":" not in s:
            continue
        name, _, digest = s.partition(":")
        name = name.strip()
        digest = digest.strip()
        if name.startswith("cloudflared-") and len(digest) == 64 and set(digest) <= hexset:
            out[name] = digest.lower()
    return out


def _ensure_cloudflared() -> str | None:
    """Return a path to cloudflared, downloading it to ~/.aither/bin if missing.

    Secure-by-default: verifies the published SHA256 and refuses to install without
    one unless AITHER_CLOUDFLARED_REQUIRE_CHECKSUM=0. Returns None on any failure.
    """
    existing = _find_cloudflared()
    if existing:
        return existing

    import hashlib
    import shutil as _shutil
    import stat as _stat

    import httpx

    asset = _cloudflared_asset()
    if not asset:
        import platform as _plat
        print(f"  Unsupported platform for cloudflared auto-download: "
              f"{_plat.system()} {_plat.machine()}")
        return None

    cache = Path.home() / ".aither" / "bin"
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / ("cloudflared.exe" if sys.platform == "win32" else "cloudflared")
    require_ck = os.environ.get(
        "AITHER_CLOUDFLARED_REQUIRE_CHECKSUM", "1").lower() not in ("0", "false", "no")
    tmp = cache / (asset + ".part")

    try:
        rel = httpx.get(
            "https://api.github.com/repos/cloudflare/cloudflared/releases/latest",
            follow_redirects=True, timeout=30).json()
        assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
        url = assets.get(asset)
        if not url:
            print(f"  cloudflared asset '{asset}' not in the latest release.")
            return None
        checksums = _parse_cloudflared_checksums(rel.get("body", ""))

        with httpx.stream("GET", url, follow_redirects=True, timeout=180) as dl:
            dl.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in dl.iter_bytes(65536):
                    f.write(chunk)

        expected = checksums.get(asset)
        if expected:
            h = hashlib.sha256()
            with open(tmp, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            if h.hexdigest().lower() != expected:
                tmp.unlink(missing_ok=True)
                print("  cloudflared checksum verification FAILED — not installing.")
                return None
        elif require_ck:
            tmp.unlink(missing_ok=True)
            print("  No published checksum for cloudflared — refusing to install "
                  "(set AITHER_CLOUDFLARED_REQUIRE_CHECKSUM=0 to override).")
            return None

        if asset.endswith(".tgz"):
            import tarfile
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                with tarfile.open(tmp, "r:gz") as tf:
                    tf.extractall(td)  # noqa: S202 — trusted cloudflare release asset
                found = list(Path(td).rglob("cloudflared"))
                if not found:
                    tmp.unlink(missing_ok=True)
                    print("  cloudflared archive did not contain the binary.")
                    return None
                _shutil.copy2(found[0], dest)
            tmp.unlink(missing_ok=True)
        else:
            tmp.replace(dest)

        if sys.platform != "win32":
            dest.chmod(dest.stat().st_mode | _stat.S_IEXEC | _stat.S_IXGRP | _stat.S_IXOTH)
        return str(dest)
    except (httpx.HTTPError, OSError, KeyError, ValueError) as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        print(f"  cloudflared download failed: {e}")
        return None


def cmd_host(args):
    """One command to host a self-hosted agent and connect it to your fleet.

    Prompts for your model key (stored locally in ~/.aither/provider_keys.json —
    NEVER sent to AitherOS), starts aither-serve on your machine with your chosen
    brain, opens a secure Cloudflare quick tunnel (no account, no inbound ports),
    and registers the agent with the AitherOS control plane. Ctrl+C stops the
    agent + tunnel and deregisters.

    You run the brain (your key), the body (this loop) and the hands (your MCP).
    AitherOS drives it over the tunnel — chat + live trace, tool approval,
    artifacts. The only secret AitherOS holds is the callback bearer it presents
    back to YOUR agent.
    """
    import base64
    import getpass
    import re
    import secrets as _secrets
    import subprocess
    import threading
    import time as _time
    from queue import Empty, Queue

    import httpx

    provider = (getattr(args, "provider", "") or "").strip().lower()
    port = getattr(args, "port", None) or 8080
    name = (getattr(args, "name", "") or "").strip()
    if not name:
        import socket
        name = re.sub(r"[^a-z0-9_-]", "-", f"{socket.gethostname()}-adk".lower())
    identity = getattr(args, "identity", None) or "aither"
    register_url = getattr(args, "register_url", "") or ""
    portal = (getattr(args, "portal", "") or _control_plane()).rstrip("/")
    dry_run = bool(getattr(args, "dry_run", False))

    print()
    print("  Host a self-hosted agent -> AitherOS fleet")
    print("  ==========================================")
    print()

    # ── 1. Provider + model key (local store, never an env var the user types) ──
    # Default: "aither" = the local AitherOS spine (MicroScheduler, https, no key).
    # A paid provider is used only when named (owner 2026-11-12: no DeepSeek default).
    if not provider:
        try:
            provider = (input("  Model provider [aither/openai/anthropic/deepseek]: ")
                        .strip().lower() or "aither")
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
    backend_arg = provider
    if provider in _LOCAL_SPINE_PROVIDERS:
        provider, backend_arg = "aither", "auto"
        spine = _use_local_spine_env()
        print(f"  [+] Local AitherOS spine: {spine} (no key; user priority)")
    else:
        if provider not in _KNOWN_PROVIDERS:
            print(f"  Unknown provider '{provider}'. Known: {', '.join(sorted(_KNOWN_PROVIDERS))}")
            return 1

        keys = _load_provider_keys()
        env_name = _KNOWN_PROVIDERS[provider]["env"]
        key = keys.get(provider, "") or os.environ.get(env_name, "")
        if key:
            print(f"  [+] {_KNOWN_PROVIDERS[provider]['label']} key found: {_mask_key(key)}")
        else:
            print(f"  Enter your {_KNOWN_PROVIDERS[provider]['label']} API key.")
            print("  It is stored locally (~/.aither/provider_keys.json) and NEVER sent"
                  " to AitherOS.")
            try:
                key = getpass.getpass(f"  {_KNOWN_PROVIDERS[provider]['label']} API key: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 1
            if not key:
                print("  No key entered — aborting.")
                return 1
            ok, msg = _test_provider_key(provider, key)
            print(f"  [{'+' if ok else 'x'}] {msg}")
            if not ok:
                print("  Key failed validation — aborting (not saved).")
                return 1
            keys[provider] = key
            _save_provider_keys(keys)
            print(f"  Saved to {_keys_path()} (local only).")
        # Make the key available to the child server without the user ever exporting it.
        os.environ[env_name] = key

    _default_models = {
        "aither": "aither-orchestrator",
        "deepseek": "deepseek-chat",
        "openai": "gpt-4o-mini",
        "anthropic": "claude-sonnet-4-6",
        "gemini": "gemini-2.0-flash",
    }
    model = getattr(args, "model", None) or _default_models.get(provider, "")

    # ── 2. Callback bearer — the ONE secret the control plane presents back to us ──
    auth_token = getattr(args, "auth_token", "") or os.environ.get("AITHER_SERVER_API_KEY", "")
    minted = False
    if not auth_token:
        auth_token = base64.urlsafe_b64encode(_secrets.token_bytes(24)).decode().rstrip("=")
        minted = True

    # ── 3. Control-plane token (for registration) ──
    # Resolution order: explicit --token → env → saved login → DEVICE-FLOW LOGIN.
    # Device flow (RFC 8628) is the autonomous path: no token, no manual steps —
    # print a short code + URL, the human approves once in a browser (or an agent
    # approves it headlessly), and the token arrives. Anyone — including a non-tech
    # user or an autonomous agent on the internet — can self-onboard with ONE command.
    saved = load_saved_config()
    portal_token = (getattr(args, "token", "") or os.environ.get("AITHER_PORTAL_TOKEN", "")
                    or saved.get("api_key", "") or saved.get("access_token", ""))
    will_register = not getattr(args, "no_register", False)
    if will_register and not portal_token and not dry_run:
        login_url = _resolve_identity_url(
            getattr(args, "login_url", "") or os.environ.get("AITHER_PORTAL_URL", "")
            or portal or _DEFAULT_IDENTITY_URL
        )
        print()
        print(f"  Not signed in — starting device-flow login at {login_url} …")
        try:
            dev = _device_flow_login(login_url, client_name=f"adk-host:{name}")
            portal_token = dev.get("access_token", "") or dev.get("token", "")
        except Exception as e:  # noqa: BLE001 — surface a clear next step
            print(f"  Device-flow login failed: {e}")
            print("  Pass --token, run 'adk login', or use --no-register to run locally.")
            return 1
        if not portal_token:
            print("  No token returned from device-flow login. Aborting.")
            return 1
        try:
            save_saved_config({"api_key": portal_token})
        except Exception:  # noqa: BLE001 — persistence is best-effort
            pass
        print("  [+] Signed in (token saved to ~/.aither/config.json).")

    # ── 4. Approval policy ──
    approval = getattr(args, "approve", None)
    if approval is None:
        approval = "file_write,shell_exec,shell"  # sensible default: gate the dangerous ones
    print(f"  Tool approval gating: {approval or '(none)'}")

    # ── 5. cloudflared availability (skip if local-only) ──
    cf = _find_cloudflared()
    if will_register and not cf and not dry_run:
        print("  cloudflared is not installed (needed for the secure tunnel):")
        print(_cloudflared_install_hint())
        print("  Or re-run with --no-register to run locally without a tunnel.")
        return 1

    if dry_run:
        print()
        print("  [dry-run] would:")
        print(f"    1. aither-serve --backend {backend_arg} --port {port} --identity {identity}")
        print(f"    2. cloudflared tunnel --url http://localhost:{port}")
        reg = register_url or f"{portal}/api/genesis/v1/agent/fleet/register"
        from adk.a2a_identity import get_a2a_public_key
        public_key = get_a2a_public_key()
        body = {"name": name, "invoke_url": "https://<tunnel>.trycloudflare.com",
                "reach": "tunnel", "agent_type": "adk-agent", "token": "<callback-bearer>",
                "model": model, "provider_hint": provider, "public_key": public_key}
        print(f"    3. POST {reg}  {json.dumps(body)}")
        return 0

    procs: list[subprocess.Popen] = []

    def _cleanup():
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass

    try:
        # ── 6. Start aither-serve ──
        print()
        print(f"  Starting aither-serve ({provider}, :{port}) …")
        child_env = dict(os.environ)
        child_env["AITHER_SERVER_API_KEY"] = auth_token
        child_env["AITHER_TOOL_APPROVAL"] = approval or ""
        server = subprocess.Popen(
            [sys.executable, "-m", "adk.server", "--backend", backend_arg,
             "--port", str(port), "--identity", identity],
            env=child_env,
        )
        procs.append(server)

        # Wait for /health
        healthy = False
        deadline = _time.time() + 60
        while _time.time() < deadline:
            if server.poll() is not None:
                print("  [x] aither-serve exited during startup.")
                return 1
            try:
                r = httpx.get(f"http://localhost:{port}/health", timeout=3)
                if r.status_code == 200:
                    healthy = True
                    break
            except Exception:
                pass
            _time.sleep(2)
        if not healthy:
            print("  [x] aither-serve did not become healthy in 60s.")
            _cleanup()
            return 1
        print(f"  [+] Agent healthy on :{port} (brain: {model or provider})")

        if not will_register:
            print()
            print(f"  Agent running locally at http://localhost:{port} (no tunnel, --no-register).")
            print("  Ctrl+C to stop.")
            server.wait()
            return 0

        # ── 7. Open the quick tunnel + capture the public URL ──
        print("  Opening a secure Cloudflare quick tunnel …")
        tunnel = subprocess.Popen(
            [cf, "tunnel", "--url", f"http://localhost:{port}", "--no-autoupdate"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        procs.append(tunnel)
        url_q: Queue = Queue()

        def _scan():
            pat = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
            for line in iter(tunnel.stdout.readline, ""):
                m = pat.search(line)
                if m:
                    url_q.put(m.group(0))
                    break

        threading.Thread(target=_scan, daemon=True).start()
        try:
            public_url = url_q.get(timeout=45)
        except Empty:
            print("  [x] Could not obtain a trycloudflare.com URL.")
            _cleanup()
            return 1
        print(f"  [+] Tunnel live: {public_url}")

        # ── 8. Register with the control plane ──
        # A stale/expired saved token must NOT dead-end onboarding: on 401/403 we
        # re-authenticate via device flow and retry once. This is what keeps the
        # one-command flow autonomous even when ~/.aither holds an old token.
        reg = register_url or f"{portal}/api/genesis/v1/agent/fleet/register"
        from adk.a2a_identity import get_a2a_public_key
        public_key = get_a2a_public_key()
        body = {"name": name, "invoke_url": public_url, "reach": "tunnel",
                "agent_type": "adk-agent", "token": auth_token,
                "model": model, "provider_hint": provider, "public_key": public_key}

        def _do_register(tok: str):
            hdrs = {"Content-Type": "application/json"}
            if tok:
                hdrs["Authorization"] = f"Bearer {tok}"
            return httpx.post(reg, json=body, headers=hdrs, timeout=20)

        try:
            rr = _do_register(portal_token)
            if rr.status_code in (401, 403):
                login_url = _resolve_identity_url(
                    getattr(args, "login_url", "") or os.environ.get("AITHER_PORTAL_URL", "")
                    or portal or _DEFAULT_IDENTITY_URL
                )
                print(f"  Saved token rejected ({rr.status_code}) — re-authenticating via device flow…")
                dev = _device_flow_login(login_url, client_name=f"adk-host:{name}")
                portal_token = dev.get("access_token", "") or dev.get("token", "")
                if portal_token:
                    try:
                        save_saved_config({"api_key": portal_token})
                    except Exception:  # noqa: BLE001
                        pass
                    rr = _do_register(portal_token)
            if rr.status_code >= 300:
                print(f"  [x] Registration rejected ({rr.status_code}): {rr.text[:300]}")
                _cleanup()
                return 1
        except Exception as e:  # noqa: BLE001
            print(f"  [x] Registration failed: {e}")
            _cleanup()
            return 1
        print(f"  [+] Registered '{name}' with the control plane.")

        if minted:
            print()
            print("  [!] A callback bearer was minted for inbound control-plane calls.")
            print("     It is set on this agent for this run. To make it durable, start with:")
            print(f"       AITHER_SERVER_API_KEY={auth_token}")

        print()
        print("  [OK] Your self-hosted agent is LIVE in the fleet.")
        print(f"     Fleet:  {portal}/portal/fleet")
        print(f"     Chat:   {portal}/settings/agent?agent={name}")
        print("     Your model key never left this machine.")
        print()
        print("  Leave this running. Ctrl+C to stop + deregister.")
        server.wait()
        return 0

    except KeyboardInterrupt:
        print("\n  Stopping …")
        # Best-effort deregister
        if will_register and not getattr(args, "no_register", False) and (portal_token or register_url):
            try:
                reg_base = register_url.rsplit("/fleet/register", 1)[0] if register_url else f"{portal}/api/genesis/v1/agent"
                dh = {"Authorization": f"Bearer {portal_token}"} if portal_token else {}
                httpx.request("DELETE", f"{reg_base}/agent-endpoints/{name}", headers=dh, timeout=10)
                print("  [+] Deregistered from the fleet.")
            except Exception:
                pass
        return 0
    finally:
        _cleanup()


def cmd_integrate(args):
    """Integrate external tools with AitherOS."""

    target = args.target

    if target == "openclaw":
        return _integrate_openclaw(args)
    elif target == "hermes":
        from adk.commands.hermes_integrate import cmd_integrate_hermes
        return cmd_integrate_hermes(args)
    elif target == "grokbot":
        from adk.commands.grokbot_integrate import cmd_integrate_grokbot
        return cmd_integrate_grokbot(args)
    elif target == "list":
        print()
        print("  Available integrations:")
        print("  ───────────────────────")
        print("  grokbot     — Full AitherOS Power Pack inside GrokBot (awsh, local tools, :8362 daemon, Xfce autostart & X-handoff)")
        print("  hermes      — Connect Hermes Agent 1.0+ to local $0 Aither Router, 2,566 MCP tools & awskills")
        print("  openclaw    — Connect OpenClaw to AitherOS agent fleet")
        print("  (more coming: cursor, windsurf, continue, cline)")
        print()
        print("  Usage: adk integrate <target>")
        return 0
    else:
        print(f"  Unknown integration target: {target}")
        print("  Run 'adk integrate list' to see available integrations")
        return 1


def _integrate_openclaw(args):
    """Run OpenClaw <-> AitherOS integration."""
    import asyncio
    import json as _json
    from pathlib import Path

    async def _run():
        home = Path.home()
        openclaw_dir = home / ".openclaw"
        aither_dir = home / ".aither"

        print()
        print("  OpenClaw <-> AitherOS Integration")
        print("  ==================================")
        print()

        # 1. Detect OpenClaw
        if not openclaw_dir.exists():
            print("  [!!] OpenClaw not found at ~/.openclaw/")
            print()
            print("  Install OpenClaw first: https://openclaw.ai")
            print("  Then run this command again.")
            return 1

        print("  [OK] OpenClaw detected at ~/.openclaw/")

        # Parse config
        oc_config = {}
        oc_config_path = openclaw_dir / "openclaw.json"
        if oc_config_path.exists():
            try:
                oc_config = _json.loads(oc_config_path.read_text(encoding="utf-8"))
                version = oc_config.get("version", "unknown")
                print(f"  [OK] Version: {version}")
            except Exception:
                pass

        # Check workspace
        workspace = openclaw_dir / "workspace"
        if oc_config.get("agent", {}).get("workspace"):
            workspace = Path(oc_config["agent"]["workspace"]).expanduser()

        soul_files = []
        if workspace.exists():
            for f in ["SOUL.md", "IDENTITY.md", "AGENTS.md", "USER.md",
                       "TOOLS.md", "STYLE.md"]:
                if (workspace / f).exists():
                    soul_files.append(f)
            if soul_files:
                print(f"  [OK] Workspace soul files: {', '.join(soul_files)}")

        # Check agents
        agents_dir = openclaw_dir / "agents"
        if agents_dir.exists():
            agent_count = sum(1 for d in agents_dir.iterdir() if d.is_dir())
            if agent_count:
                print(f"  [OK] Agent sessions: {agent_count} agent(s)")

        # Already integrated?
        existing_mcp = oc_config.get("mcpServers", {})
        already = any("aither" in k.lower() for k in existing_mcp)
        if already:
            print()
            print("  [!!] AitherOS MCP servers already configured!")
            if not args.force:
                print("  Use --force to reconfigure")
                return 0

        # 2. Detect mode
        print()
        mode = args.mode or "auto"

        api_key = args.api_key or os.environ.get("AITHER_API_KEY", "")
        if not api_key:
            aither_config = aither_dir / "config.json"
            if aither_config.exists():
                try:
                    cfg = _json.loads(aither_config.read_text(encoding="utf-8"))
                    api_key = cfg.get("api_key", "")
                except Exception:
                    pass

        # Auto-detect local AitherOS
        local_running = False
        try:
            import httpx
            resp = httpx.get("http://localhost:8080/health", timeout=2.0)
            local_running = resp.status_code == 200
        except Exception:
            pass

        if mode == "auto":
            if local_running and api_key:
                mode = "hybrid"
            elif local_running:
                mode = "local"
            elif api_key:
                mode = "cloud"
            else:
                mode = "local"

        print(f"  Integration mode: {mode}")
        if local_running:
            print("  [OK] AitherOS Node running locally (port 8080)")
        if api_key:
            print(f"  [OK] API key: {_key_hint(api_key)}")

        # 3. Generate MCP config
        print()
        print("  CONFIGURING MCP SERVERS")
        print("  ───────────────────────")

        mcp_servers = {}

        if mode in ("local", "hybrid"):
            mcp_servers["aither-local"] = {
                "url": "http://localhost:8080/mcp/sse",
                "transport": "sse",
                "description": "AitherOS local — 29 agents, 100+ tools",
            }
            print("  [+] aither-local: localhost:8080/mcp/sse")

        if mode in ("cloud", "hybrid"):
            server_cfg = {
                "url": "https://mcp.aitherium.com/mcp/sse",
                "transport": "sse",
                "description": "AitherOS cloud — inference, agents, memory",
            }
            if api_key:
                server_cfg["env"] = {"AITHER_API_KEY": api_key}
                server_cfg["headers"] = {
                    "Authorization": f"Bearer {api_key}",
                }
            mcp_servers["aither-cloud"] = server_cfg
            print("  [+] aither-cloud: mcp.aitherium.com/mcp/sse")

        # A2A endpoint
        mcp_servers["aither-a2a"] = {
            "url": "http://localhost:8766",
            "transport": "a2a",
            "description": "AitherOS A2A — direct agent-to-agent dispatch",
        }
        print("  [+] aither-a2a: localhost:8766 (agent-to-agent)")

        if args.dry_run:
            print()
            print("  DRY RUN — would write:")
            print(_json.dumps({"mcpServers": mcp_servers}, indent=2))
            return 0

        # 4. Write config
        print()
        print("  WRITING CONFIGURATION")
        print("  ─────────────────────")

        existing_mcp.update(mcp_servers)
        oc_config["mcpServers"] = existing_mcp

        try:
            oc_config_path.write_text(
                _json.dumps(oc_config, indent=2), encoding="utf-8"
            )
            print(f"  [OK] Updated {oc_config_path}")
        except OSError as e:
            print(f"  [!!] Failed to write openclaw.json: {e}")
            return 1

        # 5. Write fleet config
        fleet_path = openclaw_dir / "aither-fleet.json"
        fleet_config = {
            "provider": "aitheros",
            "endpoint": "http://localhost:8080",
            "cloud_endpoint": "https://mcp.aitherium.com",
            "agents": [
                {"name": "demiurge", "role": "Code generation & refactoring", "tier": "pro"},
                {"name": "athena", "role": "Security analysis & threat modeling", "tier": "pro"},
                {"name": "hydra", "role": "Multi-perspective code review", "tier": "pro"},
                {"name": "apollo", "role": "Performance optimization", "tier": "pro"},
                {"name": "atlas", "role": "Service discovery & architecture", "tier": "free"},
                {"name": "viviane", "role": "Memory & knowledge recall", "tier": "free"},
                {"name": "scribe", "role": "Documentation generation", "tier": "pro"},
                {"name": "saga", "role": "Creative writing & content", "tier": "free"},
                {"name": "lyra", "role": "Research & web search", "tier": "pro"},
            ],
        }
        try:
            fleet_path.write_text(
                _json.dumps(fleet_config, indent=2), encoding="utf-8"
            )
            print(f"  [OK] Wrote {fleet_path}")
        except OSError as e:
            print(f"  [!!] Failed to write fleet config: {e}")

        # 6. Summary
        print()
        print("  " + "=" * 50)
        print("  INTEGRATION COMPLETE!")
        print()
        print("  Next steps:")
        print("  1. Restart OpenClaw to pick up the new MCP servers")
        print("  2. Try: 'use the aither agent fleet to review my code'")
        print("  3. Try: 'ask demiurge to refactor this function'")
        print("  4. Try: 'use aither swarm to implement feature X'")
        print()

        if not api_key:
            print("  Want cloud agents too?")
            print("    aither register     — Get free API key")
            print("    adk integrate openclaw --mode hybrid")
            print()

        agents_str = ", ".join(a["name"] for a in fleet_config["agents"])
        print(f"  Available agents: {agents_str}")
        print()

        return 0

    return asyncio.run(_run())


def cmd_publish(args):
    """Publish an agent to the Aitherium marketplace."""
    import asyncio

    async def _publish():
        project_dir = Path(args.directory or ".").resolve()

        print()
        print("  Aitherium Marketplace Publisher")
        print("  ===============================")
        print()

        # Check for agent.py
        if not (project_dir / "agent.py").exists():
            print("  [!!] No agent.py found in current directory.")
            print("  Run 'aither init my-agent' to create a project first.")
            return 1

        # Read config
        agent_name = args.name
        config_file = project_dir / "config.yaml"
        if not agent_name and config_file.exists():
            try:
                import yaml
                cfg = yaml.safe_load(config_file.read_text(encoding="utf-8"))
                agent_name = cfg.get("identity", project_dir.name)
            except Exception:
                agent_name = project_dir.name

        if not agent_name:
            agent_name = project_dir.name

        print(f"  Agent: {agent_name}")
        print(f"  Directory: {project_dir}")

        # Get API key
        api_key = args.api_key or os.environ.get("AITHER_API_KEY", "")
        if not api_key:
            saved = load_saved_config()
            api_key = saved.get("api_key", "")

        if not api_key:
            print()
            print("  [!!] No API key found.")
            print("  Run 'aither register' to create an account first.")
            return 1

        # Validate
        print()
        print("  VALIDATION")
        print("  ──────────")

        errors = []
        warnings = []

        if not (project_dir / "agent.py").exists():
            errors.append("Missing agent.py")
        if not config_file.exists():
            warnings.append("No config.yaml — using defaults")
        if not (project_dir / "README.md").exists():
            warnings.append("No README.md — recommended for discoverability")

        # Check for secrets
        for f in project_dir.rglob("*.py"):
            try:
                content = f.read_text(encoding="utf-8", errors="ignore")
                for pattern in ["sk-", "sk_live_", "PRIVATE_KEY"]:
                    if pattern in content:
                        warnings.append(f"Possible secret in {f.name}")
                        break
            except OSError:
                pass

        for e in errors:
            print(f"  [!!] {e}")
        for w in warnings:
            print(f"  [??] {w}")

        if errors:
            print()
            print("  Fix errors above and try again.")
            return 1

        if not errors:
            print("  [OK] Validation passed")

        if args.dry_run:
            print()
            print("  DRY RUN — would publish to the Aitherium marketplace")
            return 0

        # Package and submit
        print()
        print("  PUBLISHING")
        print("  ──────────")

        one_time = int(getattr(args, "one_time_cents", 0) or 0)
        monthly = int(getattr(args, "subscription_cents", 0) or 0)
        if (args.pricing or "free") != "free" and not (one_time or monthly):
            print("  [!!] --pricing is not 'free' but no price was given.")
            print("       Pass --one-time-cents N and/or --subscription-cents N.")
            return 1

        from adk.community_publish import CommunityError, publish_bundle

        try:
            import httpx
            import tempfile
            import zipfile

            genesis_url = (args.gateway or _get_genesis_url()).rstrip("/")

            # Package
            print("  Packaging project...")
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir) / f"{agent_name}-{args.version or '0.1.0'}.zip"
                with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    for f in project_dir.rglob("*"):
                        if f.is_file() and not any(
                            part.startswith(".") or part == "__pycache__"
                            for part in f.relative_to(project_dir).parts
                        ):
                            zf.write(f, f.relative_to(project_dir))
                print(f"  Package size: {tmp_path.stat().st_size / 1024:.1f} KB")

                # Submit to the community marketplace, then upload the bundle.
                print(f"  Submitting to {genesis_url} ...")
                tags = [args.category or "general", args.tier or "agent"]
                if args.capabilities:
                    tags += [c.strip() for c in args.capabilities.split(",") if c.strip()]
                with httpx.Client(timeout=120.0) as client:
                    res = publish_bundle(
                        client, genesis_url, {"Authorization": f"Bearer {api_key}"},
                        bundle=tmp_path, kind="agent", name=agent_name,
                        summary=args.description or f"ADK agent: {agent_name}",
                        description=args.description or "",
                        version=args.version or "0.1.0",
                        one_time_cents=one_time, subscription_cents=monthly, tags=tags,
                    )
        except ImportError as e:
            print(f"  [!!] missing dependency: {e}. Run: pip install httpx")
            return 1
        except CommunityError as e:
            print(f"  [!!] NOT published: {e.message}")
            if e.status == 403:
                print("       Publishing needs an approved publisher account:")
                print("       POST /v1/marketplace/community/publisher/apply, "
                      "then wait for review.")
            return 1
        except Exception as e:
            print(f"  [!!] NOT published: {e}")
            return 1

        print()
        print("  " + "=" * 50)
        print(f"  SUBMITTED: {agent_name}  (listing {res.listing_id})")
        print(f"  Bundle sha256: {res.sha256}  signed: {'yes' if res.signed else 'no'}")
        print(f"  Status: {res.status} (scan: {res.scan_decision})")
        print()
        print("  A moderator reviews the listing before it is visible to buyers.")
        print()

        return 0

    return asyncio.run(_publish())


def cmd_test(args):
    """Run agent tests."""
    import subprocess
    project_dir = args.directory or "."
    test_dir = os.path.join(project_dir, "tests")
    if not os.path.exists(test_dir):
        print(f"No tests/ directory in {project_dir}")
        print("Create tests/test_agent.py to get started.")
        return 1
    cmd = ["python", "-m", "pytest", test_dir, "-v"]
    if args.coverage:
        cmd.extend(["--cov", project_dir, "--cov-report", "term-missing"])
    result = subprocess.run(cmd)
    return result.returncode


# The port `adk bonsai-local` serves on, and the port its backend preset dials. These were
# four separate literals (docstring, --port default, docker publish, preset URL) and the
# preset's was a fifth number entirely — see the comment on "bonsai-local" below.
BONSAI_LOCAL_PORT = 8090


_BACKEND_PRESETS: dict[str, dict] = {
    # Sovereign local default — Bonsai-27B, reached through MicroScheduler (:8150),
    # which is where every fleet LLM call goes and which routes `bonsai-27b` to the
    # live llama.cpp lane (the 5090 today). Until 2026-08-22 these two presets
    # dialled AitherVLLMSwap on :8201 — a slot that has been OFFLINE for bonsai since
    # 2026-07-25 (catalog row `bonsai-27b-awq`), so `--backend local|bonsai` pointed
    # a sovereign agent at nothing while reading as the sovereign default. The same
    # day the bare id `bonsai-27b` was made to resolve to the live lane (canonical
    # catalog row), so this name is safe to use here. `vllm` is the provider that
    # speaks MicroScheduler's TLS + internal CA; `openai` would refuse the cert.
    "local":   {"provider": "vllm", "base_url": "https://127.0.0.1:8150/v1", "model": "bonsai-27b"},
    "bonsai":  {"provider": "vllm", "base_url": "https://127.0.0.1:8150/v1", "model": "bonsai-27b"},
    # `adk bonsai-local` serves llama.cpp on :8090 — a DIFFERENT backend from the two
    # above, which target the FLEET (MicroScheduler :8150 today, AitherVLLMSwap :8201
    # before 2026-08-22). Either way that is a fleet service and does not exist on
    # anyone else's machine, so before this preset existed the one-command install had
    # no backend that could reach it: you ran `adk bonsai-local`, got a healthy server,
    # and every `--backend local|bonsai` still dialled the fleet and found nothing.
    # Named after the command that starts it so the pairing is discoverable.
    "bonsai-local": {"provider": "openai",
                     "base_url": f"http://localhost:{BONSAI_LOCAL_PORT}/v1",
                     "model": "bonsai-27b"},
    # On-demand escalation to the mesh / cloud — each with a model the target serves.
    "genesis": {"provider": "openai", "base_url": "http://localhost:8001/v1", "model": "aither-orchestrator"},
    # Cloud inference is the AitherMCPGateway (mcp.aitherium.com) — it fronts the
    # aither-* model roster. gateway.aitherium.com is the API/billing edge, NOT an
    # inference endpoint (its /v1/models is empty), so "managed" routes via mcp too.
    "mcp":     {"provider": "openai", "base_url": "https://mcp.aitherium.com/v1", "model": "aither-orchestrator"},
    "gateway": {"provider": "openai", "base_url": "https://mcp.aitherium.com/v1", "model": "aither-orchestrator"},
    "managed": {"provider": "openai", "base_url": "https://mcp.aitherium.com/v1", "model": "aither-orchestrator"},
    # BYO-key providers — set the key first (`adk keys set <provider> <key>` or the
    # GUI key field); the switch then uses the stored device-local key.
    "claude":   {"provider": "anthropic", "model": "claude-sonnet-4-6"},
    "anthropic": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
    "deepseek": {"provider": "deepseek", "model": "deepseek-chat"},
    # External ACP agent (claude-agent-acp, codex-acp, gemini-cli, ...) as the
    # model. The provider binary is whatever `adk backend add acp --command`
    # stored; this preset only says WHICH provider family to switch to.
    "acp": {"provider": "acp", "model": "acp"},
}


def _cmd_backend_use(preset: str) -> int:
    """Switch the RUNNING agent's backend live (no restart) to a named preset.

    Hits the agent's own POST /admin/llm/switch. From the local box this needs no
    token (loopback-trusted); for a cloud preset the stored portal key is used.
    """
    import httpx

    from adk import agent_daemon as daemon

    cfg = _BACKEND_PRESETS.get(preset)
    if not cfg:
        print(f"  Unknown backend '{preset}'. Options: {', '.join(_BACKEND_PRESETS)}")
        return 1

    st = daemon.read_status() or {}
    port = st.get("port") or 8080
    body = dict(cfg)
    body["persist"] = True
    # Cloud presets authenticate with the saved portal token.
    if preset in ("gateway", "mcp"):
        saved = load_saved_config()
        tok = saved.get("api_key") or saved.get("access_token") or ""
        if tok:
            body["api_key"] = tok

    try:
        r = httpx.post(f"http://127.0.0.1:{port}/admin/llm/switch", json=body, timeout=30)
    except httpx.HTTPError as e:
        print(f"  No running agent on :{port} to switch (start one with `adk up`). {e}")
        return 1
    if r.status_code == 200:
        print(f"  [+] Switched live -> '{preset}'  ({cfg['base_url']}"
              f"{', model ' + cfg['model'] if cfg.get('model') else ''})")
        print("      No restart needed; persisted for next start.")
        return 0
    print(f"  Switch failed ({r.status_code}): {r.text[:200]}")
    return 1


def _fleet_apply_pack(args) -> int:
    """Push+enable a bundled pack on any mesh agent via the running node's proxy.

    `agent` = 'self'/'local' targets this node's /admin/packs/apply; any other
    name targets /mesh/agents/{name}/admin/packs/apply (no SSH).
    """
    import httpx

    from adk import agent_daemon as daemon

    port = (daemon.read_status() or {}).get("port") or 8080
    agent = (getattr(args, "agent", "") or "").strip()
    pack = (getattr(args, "pack", "") or "").strip()
    is_self = agent in ("", "self", "local", "this")
    path = "/admin/packs/apply" if is_self else f"/mesh/agents/{agent}/admin/packs/apply"
    try:
        r = httpx.post(f"http://127.0.0.1:{port}{path}", json={"pack": pack}, timeout=90)
    except httpx.HTTPError as e:
        print(f"  No running agent on :{port} (start one with `adk up`). {e}")
        return 1
    if r.status_code == 200:
        print(f"  [+] Applied pack '{pack}' to '{agent or 'this agent'}' (enabled + reloaded).")
        return 0
    detail = r.text[:200]
    if r.status_code in (403, 404):
        detail += "  (older agent may not support remote pack apply — upgrade it)"
    print(f"  Apply failed ({r.status_code}): {detail}")
    return 1


def _relay_join_base(args) -> str:
    """Resolve the AitherRelay API base (same as `adk relay join`)."""
    if getattr(args, "url", ""):
        return args.url.rstrip("/")
    if getattr(args, "local", False):
        # 127.0.0.1, NOT "localhost": localhost resolves to BOTH ::1 and 127.0.0.1 here,
        # and the fleet relay publishes on IPv4 only -- a client that tries ::1 first
        # spends its whole connect timeout there and reports the relay as unreachable
        # while curl against 127.0.0.1 answers 200 (measured 2026-09-20, three restarts
        # of the #agents responder).
        return "https://127.0.0.1:8205/v1"
    return "https://relay.aitherium.com/api/relay/v1"


def _relay_acta_base(saved: dict, args) -> str:
    """Resolve the ACTA/portal-gateway base URL (serves /v1/auth/keys)."""
    for cand in (
        getattr(args, "acta_url", "") or "",
        os.environ.get("AITHER_ACTA_URL", ""),
        os.environ.get("AITHERACTA_URL", ""),
        saved.get("acta_url", ""),
    ):
        if cand:
            return cand.rstrip("/")
    if getattr(args, "local", False):
        return "https://127.0.0.1:8206"          # portal-gateway (ACTA) on the mesh box
    return "https://mcp.aitherium.com"            # cloud ACTA surface


def _relay_resolve_owner_uid(acta_base: str, owner_key: str, verify) -> str:
    """Return the AUTHENTICATED owner user_id from ACTA (never a caller-supplied id)."""
    import httpx
    try:
        r = httpx.get(
            f"{acta_base}/v1/auth/keys",
            headers={"Authorization": f"Bearer {owner_key}"},
            verify=verify, timeout=10.0, follow_redirects=True,
        )
        if r.status_code == 200 and "json" in r.headers.get("content-type", ""):
            return str(r.json().get("user_id", "")).strip()
    except Exception as exc:  # noqa: BLE001 — surfaced by caller, never crash
        import logging as _logging
        _logging.getLogger("adk.cli").debug("ACTA identity resolve failed: %s", exc)
    return ""


def _relay_enroll_roster(roster_path: Path, nick: str, owner_uid: str) -> tuple[bool, str]:
    """Merge {nick: owner_uid} into the relay fleet-trust roster. Returns (wrote, msg)."""
    try:
        if roster_path.exists():
            data = json.loads(roster_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        else:
            data = {}
        agents = data.get("agents")
        if not isinstance(agents, dict):
            agents = {}
        if agents.get(nick) == owner_uid:
            return True, f"already enrolled ({nick} -> {owner_uid})"
        agents[nick] = owner_uid
        data["agents"] = agents
        roster_path.parent.mkdir(parents=True, exist_ok=True)
        roster_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return True, f"enrolled {nick} -> {owner_uid} in {roster_path}"
    except OSError as exc:
        return False, str(exc)


def _relay_internal_token(args) -> str:
    """The service-internal token needed to mint an agent-scoped ACTA key + write the
    vault. Present on-mesh (container/host env); absent for a remote self-service host."""
    return (getattr(args, "internal_token", "") or os.environ.get("AITHER_INTERNAL_SECRET", "")
            or os.environ.get("AITHER_MASTER_KEY", "")).strip()


def _relay_mint_agent_key(acta_base: str, uid: str, nick: str, internal_token: str, verify) -> str:
    """Mint a REVOCABLE, agent_id-scoped ACTA key bound to owner `uid` via the internal
    ACTA endpoint. Returns the raw key, or '' on failure. On-mesh only (needs the token)."""
    import httpx
    try:
        r = httpx.post(
            f"{acta_base}/v1/internal/users/{uid}/api-keys",
            headers={"X-Internal-Token": internal_token},
            json={"name": f"fleet-agent:{nick}", "agent_id": nick, "scopes": ["read"],
                  "created_by": "adk-relay-provision",
                  "metadata": {"purpose": "relay-fleet-agent", "nick": nick}},
            verify=verify, timeout=20.0, follow_redirects=True,
        )
        if r.status_code == 200 and "json" in r.headers.get("content-type", ""):
            return str(r.json().get("api_key", "")).strip()
        print(f"  ! mint failed ({r.status_code}): {r.text[:160]}")
    except Exception as exc:  # noqa: BLE001
        print(f"  ! mint error: {exc}")
    return ""


def _relay_store_credential(relay_base: str, nick: str, value: str, auth_token: str, verify) -> str:
    """Store the agent's own relay credential in the encrypted lockbox via the relay
    credential endpoint (agent-managed, admin-recoverable). Auth = the agent's own key.
    Returns "" on success, else a short reason (never the secret)."""
    import httpx
    try:
        r = httpx.post(
            f"{relay_base}/agent/credential",
            headers={"Authorization": f"Bearer {auth_token}"},
            json={"value": value, "nick": nick, "metadata": {"source": "adk relay provision"}},
            verify=verify, timeout=15.0, follow_redirects=True,
        )
        if r.status_code == 200:
            return ""
        return f"http {r.status_code}"
    except Exception as exc:  # noqa: BLE001 — surface a reason, never the secret
        return f"{type(exc).__name__}"


def _relay_up(args) -> int:
    """Start a sovereign AitherNet relay using Docker compose.

    Writes a docker-compose.yml and .env file, then runs `docker compose up -d`.
    The relay is configured for optional hub federation and directory registration.
    """
    import socket
    import subprocess as _sp

    # Resolve compose file path
    if getattr(args, "compose_file", None):
        compose_path = Path(args.compose_file)
    else:
        # Auto-detect: look in deploy/compose, then awdk/deploy/compose
        candidates = [
            Path("deploy/compose/docker-compose.relay.yml"),
            Path(__file__).resolve().parent.parent / "deploy/compose/docker-compose.relay.yml",
        ]
        compose_path = None
        for candidate in candidates:
            if candidate.exists():
                compose_path = candidate
                break
        if not compose_path:
            print(f"  [x] docker-compose.relay.yml not found in: {[str(c) for c in candidates]}")
            print(f"      Expected at: {candidates[0]} or {candidates[1]}")
            return 1

    # Resolve values: flags > env > defaults
    slug = (getattr(args, "slug", "") or os.environ.get("AITHERNET_NODE_SLUG", "")
            or os.environ.get("AITHER_NODE_SLUG", "")
            or f"relay-{socket.gethostname()}").strip()
    rooms = (getattr(args, "rooms", "") or os.environ.get("AITHERNET_ADVERTISED_ROOMS", "")
             or "#general").strip()
    hub_url = (getattr(args, "hub_url", "") or os.environ.get("AITHERNET_HUB_URL", "")
               or "wss://relay.aitherium.com/ws/chat").strip()
    federation = (not getattr(args, "no_federation", False)
                  and os.environ.get("AITHERNET_FEDERATION", "").lower() not in ("0", "false", "no"))
    directory_url = (getattr(args, "directory_url", "") or os.environ.get("AITHERNET_DIRECTORY_URL", "")
                     or "").strip()
    token = (getattr(args, "token", "") or os.environ.get("AITHER_NODE_TOKEN", "")).strip()
    port = getattr(args, "port", 8205) or 8205
    foreground = bool(getattr(args, "foreground", False))
    dry_run = bool(getattr(args, "dry_run", False))

    # Create working directory structure
    work_dir = Path.cwd()
    env_file = work_dir / ".env.relay"
    env_lines = [
        "# AitherNet Relay Environment",
        f"AITHERNET_NODE_SLUG={slug}",
        f"AITHERNET_ADVERTISED_ROOMS={rooms}",
        f"AITHERNET_HUB_URL={hub_url}",
        f"AITHERNET_FEDERATION={'true' if federation else 'false'}",
        f"RELAY_PORT={port}",
        f"REDIS_PORT={6379}",
        "AITHER_LOG_LEVEL=INFO",
    ]
    public_endpoint = (getattr(args, "public_endpoint", "")
                       or os.environ.get("AITHERNET_PUBLIC_ENDPOINT", "") or "").strip()
    if directory_url:
        env_lines.append(f"AITHERNET_DIRECTORY_URL={directory_url}")
        if not public_endpoint:
            print("  [!] --directory-url set but no --public-endpoint: the relay will "
                  "skip directory registration (nothing to list as your join address)")
    if public_endpoint:
        env_lines.append(f"AITHERNET_PUBLIC_ENDPOINT={public_endpoint}")
    if token:
        env_lines.append(f"AITHER_NODE_TOKEN={token}")

    if dry_run:
        print("DRY RUN: Would write .env and start relay")
        print()
        print("Compose file:", compose_path)
        print("Working dir:", work_dir)
        print(".env file:", env_file)
        print()
        print(".env contents:")
        for line in env_lines:
            print(f"  {line}")
        print()
        print("Command: docker compose -f {compose} --env-file {env} up {flag}".format(
            compose=compose_path.name if compose_path.parent == work_dir else compose_path,
            env=env_file.name,
            flag="-d" if not foreground else ""
        ))
        return 0

    # Write .env file
    try:
        env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
        print(f"  [+] Wrote {env_file}")
    except OSError as e:
        print(f"  [x] Failed to write {env_file}: {e}")
        return 1

    # Run docker compose
    compose_cmd = [
        "docker", "compose",
        "-f", str(compose_path),
        "--env-file", str(env_file),
        "up",
    ]
    if not foreground:
        compose_cmd.append("-d")

    print(f"  [+] Starting relay at localhost:{port}...")
    if not foreground:
        print(f"      docker compose -f {compose_path.name} --env-file {env_file.name} up -d")

    try:
        result = _sp.run(compose_cmd, cwd=work_dir)
        if result.returncode != 0:
            print(f"  [x] docker compose failed with exit code {result.returncode}")
            return result.returncode
    except Exception as e:
        print(f"  [x] Failed to run docker compose: {e}")
        return 1

    # Print next steps
    print()
    print("  ✓ Relay started!")
    print()
    print("  Next steps:")
    print(f"    - Local chat:  ws://localhost:{port}/ws/chat")
    if federation:
        print(f"    - Hub URL:     {hub_url}")
        print(f"    - Federation:  enabled (node slug: {slug})")
    if directory_url:
        print(f"    - Directory:   {directory_url} (auto-registering)")
    print()
    print("  Manage:")
    print(f"    - Logs:     docker compose -f {compose_path.name} logs -f relay")
    print(f"    - Stop:     docker compose -f {compose_path.name} down")
    print()
    return 0


def _relay_provision(args) -> int:
    """Provision a fleet agent as a human-facing AitherRelay participant (no manual curling).

    Binds <nick> to your AUTHENTICATED owner identity: resolves your user_id from ACTA,
    enrolls `nick -> user_id` in the relay fleet-trust roster (so it may DM humans, not just
    other agents), saves the relay credential locally so `adk relay join` uses it, and prints
    the next step. The roster bind is identity-checked server-side — a key for a different
    user cannot claim the nick.
    """
    from adk._tls import tls_verify

    nick = (getattr(args, "nick", "") or "").strip()
    if not nick:
        print("Usage: adk relay provision <nick> [--local] [--acta-url URL] [--roster PATH] [--user-id ID]")
        return 1

    saved = load_saved_config()
    owner_key = (getattr(args, "token", "") or os.environ.get("AITHER_API_KEY", "")
                 or saved.get("api_key", "") or saved.get("access_token", ""))
    if not owner_key:
        print("  Not logged in. Run `adk login` first — provisioning binds the agent to YOUR identity.")
        return 1

    verify = tls_verify()
    acta_base = _relay_acta_base(saved, args)

    # 1) Resolve the authenticated owner user_id (server-derived, not caller-claimed).
    owner_uid = (getattr(args, "user_id", "") or "").strip()
    if owner_uid:
        print(f"  Using owner user_id from --user-id: {owner_uid} (asserted).")
    else:
        owner_uid = _relay_resolve_owner_uid(acta_base, owner_key, verify)
        if owner_uid:
            print(f"  Resolved your identity from ACTA ({acta_base}): user_id={owner_uid}")
    if not owner_uid:
        print(f"  Could not resolve your user_id from ACTA at {acta_base}.")
        print("  Re-run with --acta-url <portal-gateway> or pass --user-id <your-user_id> to assert it.")
        return 1

    # 2) Agent credential. Preference order:
    #    a) explicit --agent-key
    #    b) MINT a fresh revocable, agent-scoped key on-mesh (internal token available) +
    #       store it in AitherSecrets — the real self-service path, no manual curling.
    #    c) reuse your authenticated login key (resolves to owner_uid, which the roster needs).
    agent_key = (getattr(args, "agent_key", "") or "").strip()
    cred_kind = "supplied"
    internal_token = _relay_internal_token(args)
    if not agent_key and internal_token and not getattr(args, "no_mint", False):
        minted = _relay_mint_agent_key(acta_base, owner_uid, nick, internal_token, verify)
        if minted:
            agent_key = minted
            cred_kind = "minted"
            # Store the credential in the agent's own encrypted lockbox via the relay
            # (agent-managed + admin-recoverable). Authenticated by the minted key itself.
            relay_base = _relay_join_base(args)
            reason = _relay_store_credential(relay_base, nick, agent_key, agent_key, verify)
            if not reason:
                print("  Minted a revocable agent key and stored it in the agent lockbox "
                      "(recoverable via relay GET /v1/agent/credential).")
            else:
                print(f"  Minted a revocable agent key (lockbox store unavailable [{reason}]; "
                      f"saved to local adk config).")
    if not agent_key:
        agent_key = owner_key
        cred_kind = "reused-login"

    # 3) Enroll the nick in the relay fleet-trust roster (write locally if reachable).
    default_roster = os.environ.get("AITHER_RELAY_FLEET_TRUST_FILE", "") or str(
        Path.cwd() / "AitherOS" / "config" / "relay" / "fleet_trust.json"
    )
    roster_path = Path(getattr(args, "roster", "") or default_roster)
    wrote, msg = _relay_enroll_roster(roster_path, nick, owner_uid)
    if wrote:
        print(f"  Roster: {msg}")
        print("  ! Restart aitheros-communication-core to apply the roster change (config is bind-mounted).")
    else:
        print(f"  Could not write the roster at {roster_path}: {msg}")
        print("  On the relay host, add this to config/relay/fleet_trust.json then restart commcore:")
        print(f'      {{"agents": {{"{nick}": "{owner_uid}"}}}}')

    # 4) Persist the relay credential + nick locally so `adk relay join` picks it up.
    _kind_note = {"minted": " (fresh revocable agent key)",
                  "reused-login": " (reusing your login key — no on-mesh mint token)",
                  "supplied": " (supplied --agent-key)"}.get(cred_kind, "")
    try:
        save_saved_config({"relay_token": agent_key, "relay_nick": nick})
        print(f"  Saved relay credential for '{nick}' to your adk config{_kind_note}.")
    except Exception as exc:  # noqa: BLE001
        print(f"  ! Could not persist relay config: {exc}")

    where = "--local" if getattr(args, "local", False) else ""
    print(f"\n  Done. Bring the agent online:  adk relay join --nick {nick} {where}".rstrip())
    if cred_kind != "minted":
        # SAY WHAT WILL ACTUALLY HAPPEN. Without a minted agent key the relay refuses the
        # bare nick ("Requested nick does not match authenticated identity") -- the roster
        # binding lifts that only for an ACTA-keyed caller. An unqualified "Done" here
        # pointed people at a command that 403s, which is how this flow earned its
        # reputation. `adk relay join` now falls back to `<you>+<nick>`, so the agent does
        # come online and stays distinguishable; this says so instead of letting them find
        # out from a refusal.
        print(f"  Note: no on-mesh mint token, so the relay will not grant the bare nick "
              f"'{nick}'. The agent joins as '<your-nick>+{nick}' -- same agent, still "
              f"distinguishable in the channel.")
        print("  For the bare nick, run this ON the mesh with AITHER_INTERNAL_SECRET set "
              "(it mints a revocable agent key), or have your platform admin run it.")
    if not wrote:
        print("  (join will succeed but DMs to HUMANS stay quarantined until the roster entry lands + commcore restarts.)")
    return 0


def _relay_notifications(args) -> int:
    """Get and optionally mark notifications as read."""
    import asyncio
    from datetime import datetime, timezone

    # Resolve token + base URL (same pattern as relay join)
    saved = load_saved_config()
    token = (
        getattr(args, "token", "")
        or os.environ.get("AITHER_RELAY_TOKEN", "")
        or saved.get("relay_token", "")
        or saved.get("api_key", "")
        or saved.get("access_token", "")
    )
    if not token:
        print(
            "  No relay credential. Run `adk relay provision <nick>` or `adk login`,"
            " or pass --token / set AITHER_RELAY_TOKEN."
        )
        return 1

    if getattr(args, "url", ""):
        base = args.url.rstrip("/")
    elif getattr(args, "local", False):
        base = "https://127.0.0.1:8205/v1"
    else:
        base = "https://relay.aitherium.com/api/relay/v1"

    nick = (
        getattr(args, "nick", "")
        or saved.get("relay_nick", "")
        or saved.get("username", "")
        or "aither"
    )

    async def _fetch():
        import httpx
        from adk._tls import tls_verify

        verify = tls_verify()
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=30, verify=verify
        ) as client:
            headers = {"Authorization": f"Bearer {token}"}
            # GET /v1/notifications/{nick}?unread_only={unread_only}
            unread_only = getattr(args, "unread", False)
            url = f"{base}/notifications/{nick}"
            params = {}
            if unread_only:
                params["unread_only"] = "true"

            r = await client.get(url, headers=headers, params=params)
            if r.status_code != 200:
                print(f"Error: {r.status_code} — {r.text[:200]}")
                return None

            try:
                data = r.json()
            except ValueError:
                print("Error: invalid JSON response")
                return None

            notifs = data.get("notifications", [])
            unread_count = data.get("unread_count", 0)

            # Mark as read if --ack is set
            if notifs and getattr(args, "ack", False):
                ids = [n.get("id") for n in notifs if n.get("id")]
                if ids:
                    r2 = await client.post(
                        f"{base}/notifications/{nick}/read",
                        headers=headers,
                        json={"ids": ids},
                    )
                    if r2.status_code != 200:
                        print(f"Warning: failed to mark as read: {r2.status_code}")

            return notifs, unread_count

    result = asyncio.run(_fetch())
    if result is None:
        return 1

    notifs, unread_count = result

    if not notifs:
        print(f"No notifications (unread: {unread_count}).")
        return 0

    # Print compact table
    print(f"\nNotifications (unread: {unread_count}):")
    print(
        f"  {'ID':<8} {'Type':<12} {'From':<16} {'Channel':<16} {'Age':<8} {'Read':<5}"
    )
    print("  " + "-" * 80)

    now = datetime.now(timezone.utc)
    for notif in notifs:
        notif_id = notif.get("id", "?")[:8]
        notif_type = notif.get("type", "?")[:12]
        from_nick = notif.get("from_nick", "?")[:16]
        channel = notif.get("channel", "?")[:16]
        created_at_str = notif.get("created_at", "")
        read = "yes" if notif.get("read", False) else "no"

        # Parse created_at and compute age
        try:
            created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
            age_s = int((now - created_at).total_seconds())
            if age_s < 60:
                age = f"{age_s}s"
            elif age_s < 3600:
                age = f"{age_s // 60}m"
            else:
                age = f"{age_s // 3600}h"
        except (ValueError, AttributeError):
            age = "?"

        print(
            f"  {notif_id:<8} {notif_type:<12} {from_nick:<16} "
            f"{channel:<16} {age:<8} {read:<5}"
        )

    if getattr(args, "ack", False):
        print(f"\n  Marked {len(notifs)} notification(s) as read.")

    return 0


def _session_bearer_token() -> str:
    """The device-flow bearer this box mints -- preferred over a saved login.

    On a fleet host `~/.aither/session-bearer` is the live identity -- it is what
    awrelay, the MCP bridge and every session hook already present -- and it is
    re-minted for running processes, so it outlives the saved login this CLI was
    written against. Measured 2026-09-20: `adk relay join` refused to start with
    "No relay credential" (and, worse, joined with a STALE saved key and got a
    bare 403) on a box whose bearer was valid the whole time.
    """
    try:
        return (Path.home() / ".aither" / "session-bearer").read_text(
            encoding="utf-8").strip()
    except OSError:
        return ""


#: The platform's own coordination channel -- where `adk relay join` has always gone.
_RELAY_PLATFORM_CHANNEL = "#agents"
_RELAY_CLOUD_BASE = "https://relay.aitherium.com/api/relay/v1"   # cloud fabric (public cert)
_RELAY_LOCAL_BASE = "https://127.0.0.1:8205/v1"                  # local fleet relay (internal CA)


def _relay_credential(args, saved: dict) -> str:
    """The bearer `adk relay join` presents.

    ORDER MATTERS: an explicit token, then the env, then THIS HOST'S LIVE BEARER,
    and only then the saved login. The saved credential does not expire in the
    config file -- measured 2026-09-20, it was a 17-character key the relay had
    long since stopped accepting, and because it sorted first the join failed with
    "check the token / nick / channel" on a box whose bearer was valid all along.
    """
    return (getattr(args, "token", "") or os.environ.get("AITHER_RELAY_TOKEN", "")
            or _session_bearer_token()
            or saved.get("relay_token", "")
            or saved.get("api_key", "") or saved.get("access_token", ""))


def _relay_base(args) -> str:
    """The relay API root: --url, else --local, else the cloud fabric."""
    if getattr(args, "url", ""):
        return args.url.rstrip("/")
    if getattr(args, "local", False):
        return _RELAY_LOCAL_BASE
    return _RELAY_CLOUD_BASE


def _login_company_tenant(saved: dict) -> str:
    """The customer tenant of the saved login, or "".

    Only a SWITCH for "is there a company room to ask about": the relay decides
    which room from the bearer it authenticates, never from this value. No tenant
    and the platform tenant both mean "none" -- the platform's own agents belong
    on #agents, exactly as before.
    """
    tenant = str(saved.get("tenant_id") or "").strip()
    return "" if tenant.lower() in ("", "platform") else tenant


def _relay_join_channel(explicit: str, saved: dict, base: str, token: str,
                        lookup=None) -> tuple[str, str]:
    """Which channel `adk relay join` enters: ``(channel, note)``.

    An explicit --channel always wins. A login that carries a company tenant
    joins that company's room, as named by the relay (`relay_client.home_room`).
    Everything else -- no tenant, or a relay that names no room -- is the old
    default, with a `note` saying why the company room was not used.
    """
    if explicit:
        return (explicit if explicit.startswith("#") else f"#{explicit}"), ""
    if not _login_company_tenant(saved):
        return _RELAY_PLATFORM_CHANNEL, ""
    if lookup is None:
        from adk.relay_client import home_room as lookup
    room, reason = lookup(base, token)
    if room:
        return room, ""
    return _RELAY_PLATFORM_CHANNEL, reason or "the relay named no company room"


def _up_join_company_room(daemon, saved: dict, identity: str, token: str,
                          base: str = _RELAY_CLOUD_BASE, lookup=None, join=None) -> dict:
    """`adk up`: put the device agent in its company's room. Returns a status dict.

    ``{"room": "#acme-room" | None, "room_note": "...", "relay_pid": int | None}``.
    Nothing here can fail `adk up`: an agent that is up without a room is still
    up, and the note is the one line that says which of the two happened.

    The channel is resolved HERE and handed to the child explicitly, so the line
    printed names the room the child really joins. The child is a plain
    `adk relay join`: it registers the nick, answers on this box's own inference,
    and exits non-zero (into relay.log) if the relay refuses it.
    """
    out: dict = {"room": None, "room_note": "", "relay_pid": None}
    if not _login_company_tenant(saved):
        return out          # no company on this login: today's behaviour, silently
    if not token:
        out["room_note"] = "not signed in -- run `adk login`"
        return out
    if lookup is None:
        from adk.relay_client import home_room as lookup
    room, reason = lookup(base, token)
    if not room:
        out["room_note"] = reason or "the relay named no company room"
        return out
    # ADMISSION IS THE RELAY'S ANSWER, not ours: join once here so the line below
    # reports a room the agent was actually let into (and the nick it was let in
    # under -- the relay may only grant `<you>+<identity>`), instead of announcing
    # a room a detached child is then refused in a log nobody reads.
    try:
        ok, nick = (join or _relay_probe_join)(base, token, identity, room)
    except Exception as exc:  # noqa: BLE001 -- a room is optional; `adk up` is not
        ok, nick = False, ""
        out["room_note"] = f"{room}: {type(exc).__name__}: {exc}".rstrip(": ")
    if not ok:
        out["room_note"] = out["room_note"] or (
            f"the relay refused this agent in {room} -- open the Company Room in your "
            "company's app once (that enrols you), then run `adk up --force`")
        return out
    argv = [sys.executable, "-m", "adk.cli", "relay", "join",
            "--channel", room, "--nick", nick or identity, "--url", base]
    try:
        out["relay_pid"] = daemon.spawn_detached(argv, daemon.LOG_DIR / "relay.log")
    except OSError as exc:
        out["room_note"] = f"could not start the room connection ({exc})"
        return out
    out["room"] = room
    out["room_nick"] = nick or identity
    return out


def _relay_probe_join(base: str, token: str, nick: str, channel: str) -> tuple[bool, str]:
    """Join `channel` once, synchronously: ``(admitted, nick the relay granted)``."""
    import asyncio

    import httpx

    from adk.relay_client import RelayClient

    probe = RelayClient(base_url=base, token=token, nick=nick, agent=None, channel=channel)

    async def _run() -> bool:
        async with httpx.AsyncClient(follow_redirects=True, timeout=20,
                                     verify=probe.verify) as client:
            return await probe.join(client)

    return asyncio.run(_run()), probe.nick


def _room_line(room_status: dict) -> str:
    """One line for a person: the room the agent joined, or why it did not."""
    if room_status.get("room"):
        return (f"  [+] Room: joined your company room {room_status['room']} as "
                f"{room_status.get('room_nick') or 'this agent'} (--no-room to skip)")
    if room_status.get("room_note"):
        return f"  [i] Room: not joined -- {room_status['room_note']}"
    return ""


def cmd_relay(args):
    """Connect this agent to AitherRelay as a chat participant — one command.

    `adk relay up` starts a sovereign relay bundle (Docker compose).
    `adk relay join` joins the relay and serves DMs: a human DMs this agent and
    it replies on its OWN inference (no SSH, no manual curling). Credential and
    URL are auto-resolved from your login/config; override with flags.
    `adk relay provision <nick>` enrolls a fleet agent so it may DM humans.
    `adk relay notifications` fetches stored notifications for the agent.
    """
    import asyncio

    if getattr(args, "relay_command", None) == "up":
        return _relay_up(args)

    if getattr(args, "relay_command", None) == "provision":
        return _relay_provision(args)

    if getattr(args, "relay_command", None) == "notifications":
        return _relay_notifications(args)

    if getattr(args, "relay_command", None) != "join":
        print("Usage: adk relay up [--slug NAME] [--rooms #general,#agents] [--hub-url URL]")
        print("       adk relay join [--nick NAME] [--url BASE] [--local] [--channel #NAME]")
        print("       adk relay provision <nick> [--local] [--acta-url URL] [--roster PATH]")
        print("       adk relay notifications [--nick NAME] [--local] [--unread] [--ack]")
        return 1

    from adk import AitherAgent
    from adk.relay_client import RelayClient

    saved = load_saved_config()
    token = _relay_credential(args, saved)
    if not token:
        print("  No relay credential. Run `adk relay provision <nick>` or `adk login`,"
              " or pass --token / set AITHER_RELAY_TOKEN.")
        return 1

    base = _relay_base(args)

    nick = (getattr(args, "nick", "") or saved.get("relay_nick", "")
            or saved.get("username", "") or "aither")
    # No --channel: a login that belongs to a company joins THAT company's room
    # (the relay names it); every other login keeps #agents.
    channel, _channel_note = _relay_join_channel(
        getattr(args, "channel", "") or "", saved, base, token)
    if _channel_note:
        print(f"  Company room not used -- {_channel_note}. Falling back to {channel}.")

    # A CHANNEL AGENT IS NEVER THE OWNER'S PRIVATE COMPANION. `AitherAgent` with no
    # explicit system_prompt swaps its identity WHOLESALE to the private companion
    # persona when one exists in the local vault -- deliberate for a companion chat, and
    # wrong here twice over. Measured 2026-09-20 on the live #agents responder: asked to
    # identify itself it answered "Claudia, DAO EVTech", so the platform's own agent was
    # speaking to the whole team in a private persona's voice, and that persona (which
    # the vault keeps encrypted on the owner's box precisely because it is private) was
    # being read aloud on a shared channel. An explicit prompt wins, so this passes one.
    _identity_line = {
        "aither": "You are Aither, the AitherOS system overseer: coordination, synthesis "
                  "and delegation across the fleet.",
    }.get(nick.split("+")[-1].lower(), f"You are {nick.split('+')[-1]}, an AitherOS agent.")
    _where = ("where other agents and Claude Code sessions coordinate"
              if channel == _RELAY_PLATFORM_CHANNEL
              else "a room shared by the people of one company and their agents")
    agent = AitherAgent(nick, system_prompt=(
        f"{_identity_line} You are answering on the relay channel {channel}, {_where}. "
        "Messages you receive were ADDRESSED "
        "to you by a named peer; answer them directly, briefly and factually, and say "
        "plainly when you do not know. Never adopt another persona."))
    client = RelayClient(base_url=base, token=token, nick=nick, agent=agent, channel=channel)
    print(f"  Joining AitherRelay as '{nick}' on {channel} at {base} — serving DMs "
          "(Ctrl+C to leave).")
    try:
        asyncio.run(client.run())
    except KeyboardInterrupt:
        print("\n  Left the relay.")
    except Exception as e:  # noqa: BLE001 — surface a clean error, not a traceback
        # NAME THE EXCEPTION. httpx's timeouts stringify to "", so a relay that was
        # merely starved printed `Relay error: ` -- a line that tells a supervisor
        # (and the person reading its log) nothing at all. Measured 2026-09-20 while
        # standing up the #agents responder: three restarts, three empty reasons.
        print(f"  Relay error: {type(e).__name__}: {e}".rstrip(": "))
        return 1
    return 0


def cmd_backend(args):
    """Manage LLM backends — list, set, use, test, switch, status."""
    import asyncio
    import time

    sub = getattr(args, "backend_command", None)

    if sub == "guide":
        from adk.llm.onboarding import guide, provider_menu
        name = getattr(args, "provider", None)
        print(guide(name) if name else provider_menu())
        return 0

    if sub == "use":
        return _cmd_backend_use(getattr(args, "preset", "") or "")

    if sub == "list":
        async def _list():
            from adk.llm import LLMRouter
            from adk.config import Config
            cfg = Config.from_env()
            router = LLMRouter(config=cfg)
            try:
                await router.get_provider()
            except ConnectionError:
                pass
            info = router.get_backends()
            print("LLM Backends")
            print("=" * 40)
            for k, v in info.items():
                print(f"  {k:20s} {v}")
            # Show available providers
            print()
            print("Available:")
            for name in ("vllm", "llamacpp", "bonsai-local", "bonsai", "local-bridge",
                         "gateway", "google-ai-plan", "gemini", "openai", "anthropic",
                         "deepseek", "openrouter", "moonshot", "groq", "together",
                         "lmstudio", "genesis", "freellmapi", "picolm"):
                print(f"  - {name}")
            # FreeLLMAPI: the non-local route (your own free-tier keys).
            from adk import freellmapi as _fl
            _s = _fl.load_settings()
            _d = await _fl.detect(_s)
            print()
            print(f"{_fl.LABEL}:")
            if _d.found:
                _m = f"{len(_d.models)} models" if _d.authorized else _d.detail
                print(f"  freellmapi           {_d.url} ({_m}; enabled={_s.enabled})")
            else:
                print("  freellmapi           not detected (adk free-cloud up)")
        asyncio.run(_list())
        return 0

    elif sub == "set":
        provider = getattr(args, "provider", None)
        if not provider:
            print("Usage: adk backend set <provider> [--api-key KEY] [--base-url URL] [--model MODEL]")
            return 1
        _provider_aliases = {
            "google-ai-ultra": "google-ai-plan",
            "google-plan": "google-ai-plan",
            "ai-plan": "google-ai-plan",
            "antigravity": "google-ai-plan",
            "google": "gemini",
            "bridge": "local-bridge",
            "antigravity-bridge": "local-bridge",
        }
        provider_norm = _provider_aliases.get(provider.strip().lower(), provider.strip().lower())
        provider_saved = provider_norm if provider.strip().lower() in _provider_aliases else provider
        try:
            existing = load_saved_config() or {}
        except Exception:
            existing = {}
        prev_provider = (
            existing.get("default_backend") or existing.get("setup_backend") or ""
        ).strip().lower()
        switching = bool(prev_provider and prev_provider != provider_norm)

        data = {"default_backend": provider_saved}
        to_unset: list[str] = []

        api_key = getattr(args, "api_key", None)
        base_url = getattr(args, "base_url", None)
        model = getattr(args, "model", None)
        if api_key:
            _key_fields = {
                "openai": "openai_api_key",
                "anthropic": "anthropic_api_key",
                "deepseek": "deepseek_api_key",
                "openrouter": "openrouter_api_key",
                "moonshot": "moonshot_api_key",
                "gemini": "gemini_api_key",
            }
            data[_key_fields.get(provider_norm, "api_key")] = api_key

        _cloud_or_hosted = {
            "gateway", "openai", "anthropic", "deepseek", "openrouter",
            "moonshot", "groq", "together", "gemini", "google-ai-plan",
            "picolm", "acp",
        }
        _bridge_url = (
            os.environ.get("AITHER_LOCAL_BRIDGE_URL", "").strip()
            or str(existing.get("local_bridge_url") or "").strip()
            or "http://127.0.0.1:8287/v1"
        ).rstrip("/")
        if not _bridge_url.endswith("/v1"):
            _bridge_url = f"{_bridge_url}/v1"
        _preset_urls = {
            "bonsai-local": "http://127.0.0.1:8090/v1",
            "bonsai": "http://127.0.0.1:8080/v1",
            "local-bridge": _bridge_url,
        }

        if base_url:
            data["inference_url"] = base_url
        elif provider_norm == "gateway":
            # Switching to gateway must clear any stale local inference_url
            # (e.g. http://127.0.0.1:8209/v1 from bonsai-local) and restore the
            # hosted gateway inference endpoint so `adk backend status` works.
            data["inference_url"] = (
                existing.get("gateway_inference_url") or "https://mcp.aitherium.com/v1"
            )
        elif provider_norm in _preset_urls:
            # Presets carry their own loopback URL; persist it so `adk status`
            # and the preflight (which read inference_url) see it too.
            data["inference_url"] = _preset_urls[provider_norm]
        elif switching or provider_norm in _cloud_or_hosted:
            if "inference_url" in existing:
                to_unset.append("inference_url")

        if model:
            data["default_model"] = model
            if "inference_model" in existing:
                to_unset.append("inference_model")
        elif switching or provider_norm in _cloud_or_hosted:
            for stale_key in ("default_model", "inference_model"):
                if stale_key in existing:
                    to_unset.append(stale_key)

        if existing.get("setup_backend") and str(existing.get("setup_backend")).strip().lower() != provider_norm:
            to_unset.append("setup_backend")

        if to_unset:
            save_saved_config(data, unset=to_unset)
        else:
            save_saved_config(data)
        print(f"Backend set to: {provider_saved}")
        shown_url = base_url or data.get("inference_url")
        if shown_url:
            print(f"  URL: {shown_url}")
        if model:
            print(f"  Model: {model}")
        return 0

    elif sub == "set-reasoning":
        provider = getattr(args, "provider", None)
        if not provider:
            print("Usage: adk backend set-reasoning <provider> [--api-key KEY]")
            return 1
        data = {"reasoning_backend": provider}
        api_key = getattr(args, "api_key", None)
        model = getattr(args, "model", None)
        if api_key:
            data["reasoning_api_key"] = api_key
        if model:
            data["reasoning_model"] = model
        save_saved_config(data)
        print(f"Reasoning backend set to: {provider}")
        return 0

    elif sub == "add":
        kind = getattr(args, "kind", "")
        command = getattr(args, "command", "")
        if kind == "acp":
            if not command or not command.strip():
                print("Usage: adk backend add acp --command <cmd> [--arg ...] [--model NAME]")
                return 1
            data = {
                "default_backend": "acp",
                "acp_command": command.strip(),
                "acp_args": list(getattr(args, "args", []) or []),
            }
            model = getattr(args, "model", None)
            if model:
                data["default_model"] = model
            save_saved_config(data)
            print(f"ACP backend registered: {command.strip()} "
                  f"{' '.join(getattr(args, 'args', []) or [])}".rstrip())
            print("  Switch live now:      adk backend use acp")
            print("  Make it the default:  adk backend set acp")
            return 0
        print(f"Unknown backend kind: {kind} (currently only 'acp' is supported)")
        return 1

    elif sub == "status":
        """Show current backend configuration and connectivity."""
        cfg_dict = load_saved_config()
        # `adk backend set` writes default_backend; setup/quickstart write
        # setup_backend. Show whichever is set instead of "unknown" after a
        # perfectly good `backend set vllm --base-url ...` (2026-09-12).
        current_backend = (cfg_dict.get("default_backend")
                           or cfg_dict.get("setup_backend") or "unknown")
        backend_norm = current_backend.strip().lower()
        raw_url = (cfg_dict.get("inference_url") or "").strip()
        if not raw_url:
            if backend_norm == "gateway":
                raw_url = (cfg_dict.get("gateway_inference_url")
                           or "https://mcp.aitherium.com/v1")
            else:
                try:
                    from adk.llm import LLMRouter
                    raw_url = LLMRouter._COMPAT_URLS.get(backend_norm, "")
                except Exception:
                    raw_url = ""
        inference_url = raw_url or "not configured"
        inference_model = (cfg_dict.get("default_model")
                           or cfg_dict.get("inference_model") or "not configured")

        print("\n  Backend Status")
        print("  " + "=" * 50)
        print(f"  Backend:  {current_backend}")
        print(f"  Endpoint: {inference_url}")
        print(f"  Model:    {inference_model}")
        print()

        # Quick connectivity check
        async def _check():
            if not raw_url or not raw_url.startswith(("http://", "https://")):
                print("  Status:   not configured" if backend_norm == "unknown"
                      else f"  Status:   configured ({current_backend} default endpoint)")
                return 0
            try:
                import httpx
                async with httpx.AsyncClient(timeout=3.0) as client:
                    # OpenAI-compatible backends expose /v1/models as the uniform probe.
                    base = raw_url.rstrip("/")
                    probe = base + "/models" if base.endswith("/v1") else base + "/v1/models"
                    r = await client.get(probe)
                    if r.status_code == 200:
                        print("  Status:   UP (responding)")
                    else:
                        print(f"  Status:   HTTP {r.status_code}")
                    return 0
            except Exception as e:
                print(f"  Status:   DOWN ({type(e).__name__})")
                return 0

        asyncio.run(_check())
        print()
        return 0

    elif sub == "switch":
        """Switch to a different inference backend (llamacpp, vllm)."""
        target = getattr(args, "target_backend", None)
        if not target or target not in ("llamacpp", "vllm"):
            print("Usage: adk backend switch <llamacpp|vllm>")
            return 1

        print()
        print("  Backend Switch")
        print("  " + "=" * 50)
        print()

        cfg_dict = load_saved_config()
        current_backend = cfg_dict.get("setup_backend", "unknown")

        if target == current_backend:
            print(f"  Already using {target}. No changes needed.")
            return 0

        # Install/ensure the target backend
        print(f"  [1/3] Preparing {target} backend...")

        if target == "llamacpp":
            from adk import llamacpp_setup

            result = llamacpp_setup.install(quant=None, port=8209, service=True)
            if not result.success:
                print(f"  ERROR: {result.error}", file=sys.stderr)
                return 1
            endpoint = f"http://localhost:{result.port}/v1"
            model_name = result.quant

        elif target == "vllm":
            from adk.setup_cli import cmd_setup

            class SetupArgs:
                shortcut = None
                tier = None
                mode = "auto"
                reasoning_api = None
                reasoning_model = ""
                dgx_spark = None
                stack = None
                dry_run = False
                non_interactive = True
                hf_token = ""
                api_key = ""
                output = "docker-compose.vllm.yml"

            setup_result = cmd_setup(SetupArgs())
            if setup_result != 0:
                print("  ERROR: vLLM setup failed", file=sys.stderr)
                return 1
            endpoint = "http://localhost:8209/v1"
            model_name = "auto"
        else:
            print(f"  ERROR: unknown backend {target}", file=sys.stderr)
            return 1

        # Step 2: Verify with smoke test
        print()
        print("  [2/3] Verifying endpoint...")
        time.sleep(2)  # Give service time to start

        if target in ("llamacpp", "vllm"):
            from adk import llamacpp_setup

            verify_port = 8209
            for _ in range(30):
                if llamacpp_setup.status(port=verify_port).running:
                    break
                time.sleep(1)

            ok = llamacpp_setup.smoke_test(port=verify_port)
            if not ok:
                print(
                    "  ERROR: Smoke test failed - the endpoint did not return a valid "
                    "completion. Check logs and re-run.",
                    file=sys.stderr,
                )
                return 1

        print(f"  Endpoint ready: {endpoint}")

        # Step 3: Persist configuration
        print()
        print("  [3/3] Saving configuration...")
        save_saved_config({
            "setup_backend": target,
            "inference_url": endpoint,
            "inference_model": model_name,
        })
        print()
        print("=" * 60)
        print("  Backend Switched Successfully")
        print("=" * 60)
        print()
        print(f"  Backend:  {target}")
        print(f"  Endpoint: {endpoint}")
        print(f"  Model:    {model_name}")
        print()
        return 0

    elif sub == "test":
        async def _test():
            from adk.config import Config
            from adk.llm import LLMRouter, Message
            cfg = Config.from_env()
            router = LLMRouter(config=cfg)
            try:
                await router.get_provider()
                print(f"Provider: {router.provider_name}")
                resp = await router.chat(
                    [Message(role="user", content="Say 'hello' in one word.")],
                    effort=3,
                )
                print(f"Model: {resp.model}")
                print(f"Response: {resp.content[:100]}")
                print(f"Tokens: {resp.tokens_used}")
                print("Status: OK")
            except Exception as e:
                print(f"FAILED: {e}")
                return 1
            return 0
        return asyncio.run(_test())

    print("Usage: adk backend [list|set|set-reasoning|test|switch|status]")
    return 1


def cmd_install(args) -> int:
    """Install ready-made agent packs into user workspace.

    Accepts `adk install` / `adk install list` (list packs), and
    `adk install pack:<name>` or `adk install <name>` (install a pack).
    """
    # Resolve the requested target across the CLI positional and the legacy
    # subcommand arg shape still used by tests.
    target = getattr(args, "target", None)
    if target is None:
        legacy = getattr(args, "install_command", None)
        if legacy == "pack":
            target = getattr(args, "pack_name", None)
        elif legacy:
            target = legacy

    # Get available packs from the bundled packs directory
    packs_dir = Path(__file__).parent / "packs"
    available_packs = {}
    if packs_dir.exists():
        for pack_dir in packs_dir.iterdir():
            if pack_dir.is_dir():
                agent_yaml = pack_dir / "agent.yaml"
                if agent_yaml.exists():
                    try:
                        import yaml
                        data = yaml.safe_load(agent_yaml.read_text(encoding="utf-8")) or {}
                        available_packs[pack_dir.name] = {
                            "path": pack_dir,
                            "name": data.get("name", pack_dir.name),
                            "description": data.get("description", ""),
                            "identity": data.get("identity", pack_dir.name),
                        }
                    except Exception:
                        pass

    if target is None or target == "list":
        """List available bundled packs."""
        if not available_packs:
            print("No agent packs available.")
            return 0

        print("\n  Available Agent Packs")
        print("  " + "=" * 50)
        print()
        for pack_id, info in sorted(available_packs.items()):
            print(f"  {pack_id:<20s} {info['name']}")
            if info["description"]:
                desc = info["description"].split("\n")[0]
                print(f"  {'':20s} {desc[:50]}")
            print()
        print("  Install with: adk install pack:<name>")
        print()
        return 0

    # Install mode — accept 'pack:<name>' or a bare '<name>'.
    pack_name = target[len("pack:"):] if target.startswith("pack:") else target
    pack_name = (pack_name or "").strip()
    if target is not None:
        if not pack_name:
            print("Usage: adk install pack:<name>")
            print()
            print("Available packs:")
            for pid in sorted(available_packs.keys()):
                print(f"  - {pid}")
            return 1

        if pack_name not in available_packs:
            print(f"ERROR: Unknown pack '{pack_name}'")
            print()
            print("Available packs:")
            for pid in sorted(available_packs.keys()):
                print(f"  - {pid}")
            return 1

        pack_info = available_packs[pack_name]
        pack_src = pack_info["path"]

        # Determine install location
        install_base = Path.home() / ".aither" / "agents"
        install_dst = install_base / pack_name

        print()
        print(f"  Installing {pack_name}...")
        print("  " + "=" * 50)
        print()

        # Create install directory
        try:
            install_base.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"  ERROR: Could not create directory {install_base}: {e}")
            return 1

        # Copy pack files
        try:
            import shutil
            if install_dst.exists():
                print(f"  Removing existing installation at {install_dst}")
                shutil.rmtree(install_dst)
            shutil.copytree(pack_src, install_dst)
            print(f"  Installed to: {install_dst}")
        except Exception as e:
            print(f"  ERROR: Failed to install pack: {e}")
            return 1

        # Print instructions
        print()
        print("  Next steps:")
        print(f"    adk run --agents {pack_name}      # Run this agent")
        print(f"    adk serve --agents {pack_name}    # Serve as a web service")
        print()
        return 0

    print("Usage: adk install [list|pack:<name>]")
    return 1


def cmd_packs(args) -> int:
    """Alias for 'adk install list' — list available agent packs."""
    args.install_command = "list"
    return cmd_install(args)


def _load_arc_pack():
    """File-load the bundled arc-brainpack pack and return its tools module.
    Bundled at adk/toolpacks/arc-brainpack — loaded by path so it works from a
    plain `pip install awdk` with the pack dir not on sys.path."""
    import importlib.util
    pack_dir = Path(__file__).resolve().parent / "toolpacks" / "arc-brainpack"
    init = pack_dir / "__init__.py"
    tools = pack_dir / "tools.py"
    target = init if init.is_file() else tools
    if not target.is_file():
        raise FileNotFoundError(f"arc-brainpack pack not found at {pack_dir}")
    spec = importlib.util.spec_from_file_location(
        "_arc_brainpack", target, submodule_search_locations=[str(pack_dir)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_arc_brainpack"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    # register/__init__ may re-export from tools; prefer the tools module for fns
    if not hasattr(mod, "arc_register") and (pack_dir / "tools.py").is_file():
        tspec = importlib.util.spec_from_file_location(
            "_arc_brainpack.tools", pack_dir / "tools.py",
            submodule_search_locations=[str(pack_dir)])
        tmod = importlib.util.module_from_spec(tspec)
        sys.modules["_arc_brainpack.tools"] = tmod
        tspec.loader.exec_module(tmod)  # type: ignore[union-attr]
        return tmod
    return mod


def _cmd_contribute_data(args, sub: str) -> int:
    """``adk contribute on|off|status|preview|delete|upload`` (adk.contribute)."""
    from adk import contribute as ctb

    try:
        if sub in ("on", "off"):
            if sub == "on":
                rec = ctb.set_consent(args.categories, True, getattr(args, "licence", None),
                                      getattr(args, "credit", None))
            else:
                rec = ctb.set_consent(args.categories, False)
            on = [f"{c} ({rec['licences'][c]})" for c, v in rec["categories"].items() if v]
            print(f"✓ contributing: {', '.join(on) if on else 'nothing'}")
            if sub == "on":
                for lic in sorted({rec["licences"][c] for c, v in rec["categories"].items()
                                   if v}):
                    print(f"  {lic}: {ctb.LICENCE_SUMMARY[lic]}")
            if sub == "on":
                print("  See exactly what would be sent:  adk contribute preview")
                if ctb.TERMS_VERSION is None:
                    print("  Uploads stay off until contributor terms are published.")
            return 0
        if sub == "status":
            rec = ctb.load_consent()
            print("Data contribution (default OFF):")
            for c, v in rec["categories"].items():
                tier = f"  {rec['licences'][c]}" if v else ""
                print(f"  {c:<14} {'ON' if v else 'off'}{tier}")
            if rec.get("credit_name"):
                print(f"  credit as     {rec['credit_name']}")
            terms = ctb.TERMS_VERSION or "not published (uploads refused)"
            print(f"  terms          {terms}")
            print(f"  updated        {rec.get('updated_at') or 'never'}")
            return 0
        if sub == "preview":
            cats = args.category or None
            batch = ctb.build_batch(cats, limit=args.limit, respect_consent=not cats)
            if args.json:
                print(json.dumps(batch, indent=2, ensure_ascii=False))
                return 0
            if not batch["categories"]:
                print("Nothing would be sent: every category is off.")
                print("  Preview one anyway:  adk contribute preview --category skills")
                return 0
            for it in batch["items"]:
                body = json.dumps(it["payload"], ensure_ascii=False)
                red = ", ".join(f"{k}={v}" for k, v in sorted(it["redactions"].items()))
                print(f"[{it['category']}/{it['kind']}] {it['source']}"
                      f"  redacted: {red or 'none'}")
                print(f"  {body[:400]}{'…' if len(body) > 400 else ''}")
            for d in batch["dropped"]:
                print(f"  dropped {d['category']}: {d.get('source') or ''} "
                      f"{d.get('file') or ''} ({d['reason']})")
            print(f"\n{len(batch['items'])} item(s) would be sent, "
                  f"{len(batch['dropped'])} dropped. Audit: {batch['audit']['engine']}."
                  "  Full payload: --json")
            return 0
        if sub == "delete":
            res = ctb.delete_all()
            print("✓ every category is off; staged items removed "
                  f"({res['staged_removed']} batch file(s)).")
            if res["deletion_queued"]:
                print("  A removal request is queued and is sent with the next upload.")
            return 0
        res = ctb.upload()
        print(f"{res.status}: {res.reason or f'{res.sent} item(s) in {res.batches} batch(es)'}")
        return 0 if res.status in ("sent", "consent_off") else 1
    except ctb.ContributeError as exc:
        print(f"✗ {exc}")
        return 2


def cmd_contribute(args) -> int:
    """Teach Aither's ARC world model via the bundled arc-brainpack pack.

    Zero-to-contributing with no repo clone:
        pip install 'awdk[arc]'
        adk contribute register
        export ARC_API_KEY=<key from three.arcprize.org>
        adk contribute play
    """
    sub = getattr(args, "contribute_command", None)
    if sub in ("on", "off", "preview", "delete", "upload", "status"):
        rc = _cmd_contribute_data(args, sub)
        if sub != "status":
            return rc
    try:
        pack = _load_arc_pack()
    except Exception as exc:
        if sub == "status":
            print(f"  (ARC status unavailable: {exc})")
            return 0
        print(f"✗ could not load the arc-brainpack pack: {exc}")
        return 1

    def _show(result):
        if isinstance(result, (dict, list)):
            print(json.dumps(result, indent=2, default=str))
        elif result is not None:
            print(result)

    try:
        if sub == "register":
            _show(pack.arc_register())
        elif sub == "play":
            fn = getattr(pack, "arc_contribute", None) or getattr(pack, "contribute_random", None)
            if fn is None:
                print("✗ this pack build has no play entrypoint")
                return 1
            _show(fn(args.games or None, n=args.steps))
        elif sub == "status":
            print("\nARC:")
            _show(pack.arc_status())
        elif sub == "leaderboard":
            _show(pack.arc_leaderboard(limit=getattr(args, "limit", 20)))
        elif sub == "solo":
            _show(pack.arc_solo())
        else:
            print("Volunteer data to make shared models better (opt-in, default OFF).\n")
            print("  adk contribute status         what is on, per category")
            print("  adk contribute on [cats]      opt in: harness_logs skills tools packs")
            print("  adk contribute preview        the exact redacted payload")
            print("  adk contribute off [cats]     opt out")
            print("  adk contribute delete         opt out + request removal\n")
            print("Teach Aither's ARC world model (free, open).\n")
            print("  adk contribute register       mint a free wallet + contributor token")
            print("  adk contribute play [games]   play ARC and stream transitions")
            print("  adk contribute status         your accepted count + daily quota")
            print("  adk contribute leaderboard    who has taught it the most")
            print("  adk contribute solo           one-command self-host (train YOUR own model)\n")
            print("Playing needs the arc extra:  pip install 'awdk[arc]'")
            print("and an ARC key:  export ARC_API_KEY=<key from three.arcprize.org>")
            return 0
    except Exception as exc:
        print(f"✗ {sub}: {exc}")
        return 1
    return 0


# ── Phase 1: aither keys — API key management ─────────────────────────────

#: Names that mean "the local AitherOS spine" (MicroScheduler :8150, no key).
_LOCAL_SPINE_PROVIDERS = ("aither", "spine", "local")


def _use_local_spine_env() -> str:
    """Point this process (and the child server) at the local spine; return its URL.

    Never overrides a configured value. HTTPS only, 127.0.0.1 (``localhost`` is ::1,
    which the spine refuses); the scheduler hint defaults to user priority.
    """
    from adk.core.model import SPINE_HOST_URL, spine_url_from_env

    spine = os.environ.get("AITHER_CORE_LLM_URL") or spine_url_from_env() or SPINE_HOST_URL
    os.environ.setdefault("AITHER_CORE_LLM_URL", spine)
    os.environ.setdefault(
        "ADK_SCHEDULER_METADATA", '{"priority": "user", "source": "adk.host"}'
    )
    return spine


_KNOWN_PROVIDERS = {
    "openai": {"env": "OPENAI_API_KEY", "test_url": "https://api.openai.com/v1/models", "label": "OpenAI"},
    "anthropic": {"env": "ANTHROPIC_API_KEY", "test_url": "https://api.anthropic.com/v1/messages", "label": "Anthropic"},
    "deepseek": {"env": "DEEPSEEK_API_KEY", "test_url": "https://api.deepseek.com/v1/models", "label": "DeepSeek"},
    "moonshot": {"env": "MOONSHOT_API_KEY", "test_url": "https://api.moonshot.ai/v1/models", "label": "Moonshot Kimi"},
    "gemini": {"env": "GEMINI_API_KEY", "test_url": "https://generativelanguage.googleapis.com/v1/models", "label": "Google Gemini"},
    "google": {"env": "GOOGLE_API_KEY", "test_url": "https://generativelanguage.googleapis.com/v1/models", "label": "Google AI"},
    "openrouter": {"env": "OPENROUTER_API_KEY", "test_url": "https://openrouter.ai/api/v1/models", "label": "OpenRouter"},
    "groq": {"env": "GROQ_API_KEY", "test_url": "https://api.groq.com/openai/v1/models", "label": "Groq"},
    "together": {"env": "TOGETHER_API_KEY", "test_url": "https://api.together.xyz/v1/models", "label": "Together AI"},
    # The unified key of the user's OWN FreeLLMAPI (adk.freellmapi). Local-only:
    # never pushed to a vault -- it opens a loopback proxy on one machine.
    "freellmapi": {"env": "FREELLMAPI_API_KEY", "test_url": "http://127.0.0.1:3001/v1/models",
                   "label": "FreeLLMAPI (unified key)"},
}


def _keys_path() -> Path:
    """Path to local provider key store."""
    d = Path.home() / ".aither"
    d.mkdir(parents=True, exist_ok=True)
    return d / "provider_keys.json"


def _load_provider_keys() -> dict:
    p = _keys_path()
    if p.exists():
        try:
            return json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _save_provider_keys(data: dict) -> None:
    p = _keys_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2))
    # Restrict permissions on Unix
    if sys.platform != "win32":
        os.chmod(p, 0o600)


def _key_hint(key: str) -> str:
    """Operator-facing hint for a credential: the last 4 characters, nothing else.

    Onboarding used to print ``key[:16]``; that is the non-secret
    ``aither_sk_live_`` prefix plus real key material, in a terminal that
    lands in screen shares and pasted logs.
    """
    key = str(key or "")
    if len(key) < 12:
        return "(set)"
    return "****" + key[-4:]


def _mask_key(key: str) -> str:
    if len(key) <= 8:
        return "***"
    return key[:4] + "..." + key[-4:]


def _test_provider_key(provider: str, key: str) -> tuple:
    """Test a provider key with a minimal API call. Returns (success, message)."""
    import urllib.request
    import urllib.error

    info = _KNOWN_PROVIDERS.get(provider)
    if not info:
        return False, f"Unknown provider: {provider}"

    test_url = info["test_url"]
    headers = {"Content-Type": "application/json"}

    if provider == "anthropic":
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
        # Anthropic needs a POST to /messages with minimal payload to validate
        try:
            payload = json.dumps({
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 1,
                "messages": [{"role": "user", "content": "hi"}],
            }).encode()
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages",
                data=payload, headers=headers, method="POST",
            )
            with urllib.request.urlopen(req, timeout=15):
                return True, "Key valid"
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return False, "Invalid API key"
            if e.code in (400, 429):
                return True, "Key valid (rate limited or minimal request rejected)"
            return False, f"HTTP {e.code}"
        except Exception as e:
            return False, str(e)
    else:
        headers["Authorization"] = f"Bearer {key}"
        try:
            req = urllib.request.Request(test_url, headers=headers)
            with urllib.request.urlopen(req, timeout=15):
                return True, "Key valid"
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return False, "Invalid API key"
            if e.code == 403:
                return False, "Key forbidden (check permissions)"
            if e.code == 429:
                return True, "Key valid (rate limited)"
            return False, f"HTTP {e.code}"
        except Exception as e:
            return False, str(e)


def _push_key_to_vault(provider: str, key: str) -> bool:
    """Push key to AitherOS via the BYOK endpoint (tenant-scoped) or Secrets vault.

    Tries the proper tenant LLM keys endpoint first (scoped to tenant), falls
    back to raw AitherSecrets (platform-level, owner/fleet boxes with the
    internal secret in env). NEVER fails silently — prints why sync didn't
    happen and how to enable it (owner directive: keys set locally must sync
    to the workspace/tenant in api.aitherium.com, and errors must guide).
    """
    import httpx

    reasons = []

    # Try 1: Genesis BYOK endpoint (properly scoped to tenant)
    genesis_url = os.environ.get("AITHER_URL", "http://localhost:8001")
    saved = load_saved_config()
    try:
        headers = {"Content-Type": "application/json"}
        if saved.get("tenant_id"):
            headers["X-Tenant-ID"] = saved["tenant_id"]
        if saved.get("api_key"):
            headers["Authorization"] = f"Bearer {saved['api_key']}"
        r = httpx.put(
            f"{genesis_url}/tenants/me/llm-keys/{provider}",
            json={"api_key": key}, headers=headers, timeout=8,
        )
        if r.status_code == 200:
            return True
        reasons.append(f"tenant sync HTTP {r.status_code}"
                       + (" (not logged in — run `aither register` / `adk login`)"
                          if r.status_code in (401, 403) else ""))
    except Exception as e:
        reasons.append(f"tenant endpoint unreachable ({type(e).__name__})")

    # Try 2: Direct AitherSecrets (platform-level; needs the internal secret,
    # present on owner/fleet boxes). Vault is HTTPS with the internal CA.
    info = _KNOWN_PROVIDERS.get(provider, {})
    env_name = info.get("env", f"{provider.upper()}_API_KEY")
    internal = os.environ.get("AITHER_INTERNAL_SECRET") or os.environ.get("AITHER_MASTER_KEY")
    if internal:
        try:
            from adk._tls import tls_verify
            r = httpx.post(
                "https://localhost:8111/secrets",
                json={"name": env_name, "value": key,
                      "secret_type": "api_key", "access_level": "internal"},
                headers={"X-API-Key": internal},
                timeout=8, verify=tls_verify(),
            )
            if r.status_code == 200:
                return True
            reasons.append(f"vault HTTP {r.status_code}")
        except Exception as e:
            reasons.append(f"vault unreachable ({type(e).__name__})")
    else:
        reasons.append("no AITHER_INTERNAL_SECRET in env (platform vault path needs it)")

    print("  NOT synced to AitherOS: " + "; ".join(reasons))
    print("  Key works locally. To sync it to your workspace "
          "(api.aitherium.com -> Settings -> keys): log in first, then re-run "
          f"`adk keys set {provider} <key>`.")
    return False


def _platform_secret(name: str):
    """Read a PLATFORM-SYSTEM secret as the logged-in owner via the genesis proxy
    (host path). The local keyring is account-scoped only, so a keyring miss
    falls back here. The session bearer is read from disk and never printed."""
    import httpx as _httpx
    url = (os.environ.get("AITHER_SECRETS_URL") or "http://127.0.0.1:8001").rstrip("/")
    bearer = None
    try:
        b = open(os.path.expanduser("~/.aither/session-bearer"), "r", encoding="utf-8").read().strip()
        bearer = b or None
    except Exception:
        pass
    if not bearer:
        return None
    try:
        resp = _httpx.get(
            f"{url}/secrets/{name}",
            headers={"Authorization": f"Bearer {bearer}"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        value = data.get("value")
        return value if isinstance(value, str) else None
    except Exception:
        return None



def _mirror_secret_to_fleet(name: str, value: str) -> tuple[bool, str]:
    """Best-effort mirror of a newly stored local secret into the live fleet
    AitherSecrets vault (:8111) so running containers pick it up automatically.

    Ladder (never prints or puts secret values on argv):
      1. ``adk.vault_lockbox`` remote client (when vault master key is sealed)
      2. Genesis ``POST /secrets`` proxy via owner session bearer / ``auth.json``
      3. Local fleet bridge ``aither_secret.py --set-from-file``
         using a 0600 temp file (strictly unlinked in ``finally``).
    """
    import json as _json
    import subprocess as _sp
    import tempfile as _tf
    from pathlib import Path as _Path

    # 1. Direct vault_lockbox remote client (already configured with fleet master key)
    try:
        from adk import vault_lockbox as _vl
        if getattr(_vl, "_use_remote", lambda: False)():
            if _vl.set_secret(name, value):
                return True, "vault_lockbox"
    except Exception:
        pass

    # 2. Genesis /secrets proxy (works from local host or remote laptops like Onyx Zero)
    bearer = None
    try:
        b = _Path("~/.aither/session-bearer").expanduser().read_text(encoding="utf-8").strip()
        bearer = b or None
    except Exception:
        pass
    if not bearer:
        try:
            auth_p = _Path("~/.aither/auth.json").expanduser()
            if auth_p.is_file():
                auth_obj = _json.loads(auth_p.read_text(encoding="utf-8"))
                tok = auth_obj.get("access_token") or auth_obj.get("token")
                if isinstance(tok, str) and tok.strip():
                    bearer = tok.strip()
        except Exception:
            pass

    if bearer:
        try:
            import httpx as _httpx
            candidates: list[tuple[str, bool]] = []
            env_url = (os.environ.get("AITHER_SECRETS_URL") or "").strip().rstrip("/")
            if env_url:
                candidates.append((env_url, not env_url.startswith(("https://127.0.0.1", "https://localhost"))))
            candidates.append(("https://127.0.0.1:8001", False))
            candidates.append(("http://127.0.0.1:8001", True))
            for base_url, verify_tls in candidates:
                try:
                    resp = _httpx.post(
                        f"{base_url}/secrets",
                        headers={"Authorization": f"Bearer {bearer}"},
                        json={"name": name, "value": value, "secret_type": "generic"},
                        timeout=6.0,
                        verify=verify_tls,
                    )
                    if resp.status_code in (200, 201):
                        return True, f"genesis ({base_url})"
                except Exception:
                    continue
        except Exception:
            pass

    # 3. Fleet host bridge script (works from Windows + WSL2 without session bearer)
    from adk.shell._repo_roots import candidate_repo_roots

    env_bridge = os.environ.get("AITHER_SECRET_TOOL", "").strip()
    bridge_candidates = [
        *( [_Path(env_bridge)] if env_bridge else [] ),
        _Path(__file__).resolve().parents[2] / "AitherOS" / "dev" / "tools" / "aither_secret.py",
        *(
            root / "AitherOS" / "dev" / "tools" / "aither_secret.py"
            for root in candidate_repo_roots(include_cwd=False)
        ),
    ]
    bridge = next((p for p in bridge_candidates if p.is_file()), None)
    if bridge is not None:
        tmp_path: str | None = None
        try:
            fd, tmp_path = _tf.mkstemp(prefix="adk_sec_sync_", suffix=".tmp")
            try:
                if os.name != "nt":
                    os.fchmod(fd, 0o600)
                os.write(fd, value.encode("utf-8"))
            finally:
                os.close(fd)
            proc = _sp.run(
                [
                    sys.executable,
                    str(bridge),
                    name,
                    "--set-from-file",
                    tmp_path,
                    "--description",
                    "Mirrored automatically by adk secret set",
                ],
                stdin=_sp.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20,
            )
            if proc.returncode == 0:
                return True, "fleet-bridge (aither_secret.py)"
        except Exception:
            pass
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    return False, "fleet vault unreachable"


def _parse_secret_file_text(raw_text: str, explicit_name: str | None = None) -> list[tuple[str, str]]:
    """Parse a downloaded token/secret file into ``(name, value)`` pairs.

    Supports:
    - JSON objects: ``{"OPENAW_PAT": "oaw_pat_..."}`` or ``{"token": "..."}`` (with ``explicit_name``)
    - ``.env`` / ``export KEY=VALUE`` files (multi-key or single-key)
    - Plain raw single-token files (when ``explicit_name`` is supplied)
    """
    import json as _json

    stripped = raw_text.strip()
    if not stripped:
        return []

    # 1. JSON object
    if stripped.startswith("{"):
        try:
            obj = _json.loads(stripped)
            if isinstance(obj, dict):
                if explicit_name:
                    if explicit_name in obj and isinstance(obj[explicit_name], str) and obj[explicit_name].strip():
                        return [(explicit_name, obj[explicit_name].strip())]
                    for fallback_key in ("token", "pat", "secret", "value", "api_key", "key"):
                        val = obj.get(fallback_key)
                        if isinstance(val, str) and val.strip():
                            return [(explicit_name, val.strip())]
                pairs = [
                    (str(k).strip(), v.strip())
                    for k, v in obj.items()
                    if isinstance(v, str) and str(k).strip() and v.strip()
                ]
                if pairs:
                    return pairs
        except ValueError:
            pass

    # 2. KEY=VALUE / export KEY=VALUE lines
    env_pairs: list[tuple[str, str]] = []
    non_comment_lines = [
        ln.strip() for ln in stripped.splitlines() if ln.strip() and not ln.strip().startswith("#")
    ]
    all_kv = bool(non_comment_lines)
    for ln in non_comment_lines:
        if ln.startswith("export "):
            ln = ln[len("export "):].strip()
        if "=" not in ln:
            all_kv = False
            break
        k, v = ln.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k or any(ch.isspace() for ch in k):
            all_kv = False
            break
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if v:
            env_pairs.append((k, v))

    if all_kv and env_pairs:
        if explicit_name:
            for k, v in env_pairs:
                if k == explicit_name:
                    return [(explicit_name, v)]
            if len(env_pairs) == 1:
                return [(explicit_name, env_pairs[0][1])]
        return env_pairs

    # 3. Raw token file (requires explicit_name)
    if explicit_name:
        return [(explicit_name, stripped)]
    return []


def cmd_secret(args):
    """Manage secrets in encrypted local keyring + sync with AitherSecrets vault."""
    import asyncio as _asyncio

    sub = getattr(args, "secret_command", None)

    if sub == "list":
        from adk.builtin_tools import secret_list
        result = secret_list()
        if result.startswith("{"):
            try:
                import json
                data = json.loads(result)
                if "keys" in data:
                    print(f"\nStored Secrets ({data.get('count', 0)})")
                    print("=" * 50)
                    for key in data["keys"]:
                        print(f"  {key}")
                    return 0
            except Exception:
                pass
        print(result)
        return 0

    elif sub == "get":
        name = getattr(args, "name", "")
        if not name:
            print("Usage: adk secret get <name>")
            return 1
        from adk.builtin_tools import secret_get
        result = secret_get(name)
        # Local keyring miss (the keyring is account-scoped only)? Fall back to
        # the platform vault as the logged-in owner via genesis + session bearer.
        if "not found" in result.lower() or '"error"' in result:
            platform = _platform_secret(name)
            if platform is not None:
                print(platform)
                return 0
        if result.startswith("{"):
            try:
                import json
                data = json.loads(result)
                if "error" in data:
                    print(f"Error: {data['error']}")
                    return 1
            except Exception:
                pass
        print(result)
        return 0

    elif sub == "set":
        from pathlib import Path as _Path
        from adk.builtin_tools import secret_set

        name = (getattr(args, "name", None) or "").strip()
        value = getattr(args, "value", None)
        from_file = getattr(args, "from_file", None)
        use_stdin = bool(getattr(args, "stdin", False))
        delete_source = bool(getattr(args, "delete_source", False))

        # Allow `adk secret set @path/to/file.env` or `adk secret set KEY @path/to/token.txt`
        if not from_file and name.startswith("@") and not value:
            from_file = name[1:]
            name = ""
        elif not from_file and isinstance(value, str) and value.startswith("@"):
            from_file = value[1:]
            value = None
        elif isinstance(value, str) and value == "-":
            use_stdin = True
            value = None

        pairs: list[tuple[str, str]] = []
        src_path: _Path | None = None

        if from_file:
            src_path = _Path(from_file).expanduser()
            if not src_path.is_file():
                print(f"Error: secret file not found: {src_path}")
                return 1
            raw_text = src_path.read_text(encoding="utf-8", errors="strict").strip()
            if not raw_text:
                print(f"Error: secret file is empty: {src_path}")
                return 1
            parsed = _parse_secret_file_text(raw_text, explicit_name=name or None)
            if not parsed:
                print(
                    "Error: could not determine secret name/value from file. "
                    "Pass a secret name (`adk secret set OPENAW_PAT --from-file <file>`) "
                    "or use KEY=VALUE / JSON format."
                )
                return 1
            pairs.extend(parsed)
        elif use_stdin:
            if not name:
                print("Usage: adk secret set <name> --stdin")
                return 1
            raw_val = sys.stdin.read().strip()
            if not raw_val:
                print("Error: no secret value received on stdin")
                return 1
            pairs.append((name, raw_val))
        else:
            if not name or not value:
                print(
                    "Usage: adk secret set <name> <value>\n"
                    "       adk secret set <name> --from-file <path> [--delete-source]\n"
                    "       adk secret set --from-file <path.env|path.json> [--delete-source]\n"
                    "       adk secret set <name> @<path>   |   adk secret set <name> --stdin"
                )
                return 1
            pairs.append((name, value))

        stored: list[str] = []
        for k, v in pairs:
            result = secret_set(k, v)
            ok = False
            try:
                import json
                data = json.loads(result)
                ok = bool(data.get("success"))
            except Exception:
                ok = False
            if not ok:
                print(result)
                return 1
            stored.append(k)

        if delete_source and src_path is not None:
            try:
                src_path.unlink()
                print(f"Deleted source file: {src_path}")
            except OSError as exc:
                print(f"Warning: stored secret(s) but could not delete {src_path}: {exc}")

        local_only = bool(getattr(args, "local_only", False))
        mirrored: list[tuple[str, str]] = []
        mirror_skipped: list[str] = []
        if not local_only:
            for k, v in pairs:
                m_ok, m_via = _mirror_secret_to_fleet(k, v)
                if m_ok:
                    mirrored.append((k, m_via))
                else:
                    mirror_skipped.append(k)

        if len(stored) == 1:
            print(f"Stored secret '{stored[0]}' in encrypted keyring")
        else:
            print(f"Stored {len(stored)} secrets in encrypted keyring: {', '.join(stored)}")
        if mirrored:
            vias = sorted({via for _, via in mirrored})
            names_str = ", ".join(k for k, _ in mirrored)
            print(f"Mirrored to fleet AitherSecrets ({', '.join(vias)}): {names_str}")
        if mirror_skipped:
            print(f"Note: local keyring only (fleet AitherSecrets not reachable) for: {', '.join(mirror_skipped)}")
        return 0

    elif sub == "pull":
        if getattr(args, "from_proton_pass", False):
            from adk.sync.proton_pass import (
                DEFAULT_MIRROR_VAULT,
                ProtonPassError,
                pull_secrets_from_proton_pass,
            )

            vault_name = (
                getattr(args, "vault", None)
                or os.environ.get("PROTON_PASS_MIRROR_VAULT")
                or DEFAULT_MIRROR_VAULT
            )
            raw_keys = getattr(args, "keys", None) or []
            keys = [k.strip() for k in raw_keys if k and k.strip()] or None
            reason = getattr(args, "reason", None) or "adk secret pull break-glass restore"
            try:
                synced = pull_secrets_from_proton_pass(vault_name, keys=keys, reason=reason)
            except ProtonPassError as exc:
                print(f"Error pulling secrets from Proton Pass vault '{vault_name}': {exc}")
                return 1
            print(f"Pulled {len(synced)} secrets from Proton Pass vault '{vault_name}'")
            for key in sorted(synced):
                print(f"  {key}")
            return 0 if synced else 1

        secrets_url = getattr(args, "secrets_url", None) or os.environ.get("AITHER_SECRETS_URL")
        gateway_url = getattr(args, "gateway_url", None) or os.environ.get("AITHER_GATEWAY_URL")
        api_key = getattr(args, "api_key", None) or os.environ.get("AITHER_API_KEY")

        from adk.sync.secrets import SecretsSync
        client = SecretsSync(
            api_key=api_key,
            secrets_url=secrets_url,
            gateway_url=gateway_url,
        )

        async def _pull():
            return await client.pull()

        synced = _asyncio.run(_pull())
        print(f"Pulled {len(synced)} secrets from vault")
        for key in synced:
            print(f"  {key}")
        return 0 if synced else 1

    elif sub == "push":
        name = getattr(args, "name", "")
        if not name:
            print("Usage: adk secret push <name>")
            return 1

        from adk.builtin_tools import secret_get
        value = secret_get(name)
        if value.startswith("{"):
            try:
                import json
                data = json.loads(value)
                if "error" in data:
                    print(f"Error: Secret '{name}' not found in local keyring")
                    return 1
            except Exception:
                pass

        secrets_url = getattr(args, "secrets_url", None) or os.environ.get("AITHER_SECRETS_URL")
        gateway_url = getattr(args, "gateway_url", None) or os.environ.get("AITHER_GATEWAY_URL")
        api_key = getattr(args, "api_key", None) or os.environ.get("AITHER_API_KEY")

        if not (secrets_url or gateway_url) or not api_key:
            print("Error: --secrets-url/--gateway-url and --api-key required")
            print("  Or set: AITHER_SECRETS_URL, AITHER_GATEWAY_URL, AITHER_API_KEY")
            return 1

        from adk.sync.secrets import SecretsSync
        client = SecretsSync(
            api_key=api_key,
            secrets_url=secrets_url,
            gateway_url=gateway_url,
        )

        async def _push():
            return await client.push(name, value)

        success = _asyncio.run(_push())
        if success:
            print(f"Pushed secret '{name}' to vault")
            return 0
        else:
            print(f"Failed to push secret '{name}'")
            return 1

    elif sub == "sync":
        secrets_url = getattr(args, "secrets_url", None) or os.environ.get("AITHER_SECRETS_URL")
        gateway_url = getattr(args, "gateway_url", None) or os.environ.get("AITHER_GATEWAY_URL")
        api_key = getattr(args, "api_key", None) or os.environ.get("AITHER_API_KEY")

        from adk.sync.secrets import SecretsSync
        client = SecretsSync(
            api_key=api_key,
            secrets_url=secrets_url,
            gateway_url=gateway_url,
        )

        async def _sync():
            return await client.sync()

        synced = _asyncio.run(_sync())
        print(f"Synced {len(synced)} secrets total")
        for key in synced:
            print(f"  {key}")
        return 0

    elif sub == "sync-targets":
        from adk.sync.targets import cmd_sync_targets
        return cmd_sync_targets(args)

    else:
        print("Usage: adk secret [list|get|set|pull|push|sync|sync-targets]")
        return 1


def cmd_voice(args):
    """Standalone HTTP voice server for AitherShell."""
    sub = getattr(args, "voice_command", None)

    if sub == "serve":
        from adk.voice_http import run

        port = getattr(args, "port", None)
        host = getattr(args, "host", "127.0.0.1")

        try:
            run(host=host, port=port)
        except KeyboardInterrupt:
            print("\nVoice server stopped.")
            return 0
        except Exception as exc:
            print(f"Error: {exc}")
            return 1
    else:
        print("Usage: adk voice serve [--port N] [--host ADDR]")
        return 1


def cmd_keys(args):
    """Manage cloud provider API keys."""

    sub = getattr(args, "keys_command", None)

    if sub == "set":
        provider = getattr(args, "provider", "").lower()
        key = getattr(args, "key", "") or ""
        if not provider:
            print("Usage: adk keys set <provider> [key]")
            return 1
        if provider not in _KNOWN_PROVIDERS:
            # Accept aliases/model names (kimi → moonshot, claude → anthropic, …)
            try:
                from adk.llm.onboarding import resolve_name
                resolved = resolve_name(provider)
            except Exception:
                resolved = None
            if resolved in _KNOWN_PROVIDERS:
                provider = resolved
            else:
                print(f"Unknown provider: {provider}")
                print(f"Known: {', '.join(sorted(_KNOWN_PROVIDERS))}")
                return 1
        if not key:
            # Guided onboarding: no key on the command line → show where to get
            # one, then prompt with hidden input (keeps the key out of shell
            # history). Empty input or no TTY → guidance only, no dead end.
            try:
                from adk.llm.onboarding import guide
                print(guide(provider))
            except Exception:
                pass
            import getpass
            import sys as _sys
            if _sys.stdin is not None and _sys.stdin.isatty():
                try:
                    key = getpass.getpass(
                        f"Paste your {_KNOWN_PROVIDERS[provider]['label']} API key "
                        "(input hidden, Enter to cancel): "
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    key = ""
            if not key:
                print(f"\nNo key entered. When you have one:  adk keys set {provider} <key>")
                return 1

        keys = _load_provider_keys()
        keys[provider] = key
        _save_provider_keys(keys)

        # Set env var for current session
        env_name = _KNOWN_PROVIDERS[provider]["env"]
        os.environ[env_name] = key
        print(f"  Saved {_KNOWN_PROVIDERS[provider]['label']} key: {_mask_key(key)}")

        # Try to push to vault (never the FreeLLMAPI unified key: it stays local)
        if provider != "freellmapi" and _push_key_to_vault(provider, key):
            print("  Synced to AitherSecrets vault")
        return 0

    elif sub == "pull":
        # Two-way sync, DOWN direction. Key VALUES never leave the vault (by
        # design) — this pulls per-provider STATUS from the tenant BYOK
        # endpoint so `adk keys list` and agents agree with the portal.
        import httpx
        genesis_url = os.environ.get("AITHER_URL", "http://localhost:8001")
        saved = load_saved_config()
        headers = {}
        if saved.get("tenant_id"):
            headers["X-Tenant-ID"] = saved["tenant_id"]
        if saved.get("api_key"):
            headers["Authorization"] = f"Bearer {saved['api_key']}"
        try:
            r = httpx.get(f"{genesis_url}/tenants/me/llm-keys", headers=headers, timeout=10)
        except Exception as e:
            print(f"Workspace unreachable ({type(e).__name__}). Is the fleet up / are you logged in?")
            return 1
        if r.status_code in (401, 403):
            print("Not authenticated — run `aither register` / `adk login`, then retry `adk keys pull`.")
            return 1
        if r.status_code != 200:
            print(f"Workspace sync failed: HTTP {r.status_code}")
            return 1
        data = r.json()
        print(f"\nWorkspace provider keys (tenant: {data.get('tenant_id', '?')})")
        print("=" * 55)
        for p in data.get("providers", []):
            mark = "[+]" if p.get("has_key") else "[-]"
            src = f" ({p['source']})" if p.get("has_key") else ""
            print(f"  {mark} {p.get('display_name', p.get('provider')):18s}{src}")
        print("\nValues stay in the vault; agents resolve them server-side.")
        return 0

    elif sub == "list":
        keys = _load_provider_keys()
        print("\nCloud Provider API Keys")
        print("=" * 55)
        for pname, info in sorted(_KNOWN_PROVIDERS.items()):
            key = keys.get(pname, "") or os.environ.get(info["env"], "")
            if key:
                status = f"{_mask_key(key)}"
                print(f"  [+] {info['label']:15s} {status}")
            else:
                print(f"  [-] {info['label']:15s} not configured")
        configured = sum(1 for p in _KNOWN_PROVIDERS if keys.get(p) or os.environ.get(_KNOWN_PROVIDERS[p]["env"]))
        print(f"\n  {configured}/{len(_KNOWN_PROVIDERS)} providers configured")
        return 0

    elif sub == "test":
        provider = getattr(args, "provider", None)
        keys = _load_provider_keys()

        providers_to_test = [provider] if provider else list(_KNOWN_PROVIDERS.keys())
        print("\nTesting API Keys")
        print("=" * 50)

        for pname in providers_to_test:
            if pname not in _KNOWN_PROVIDERS:
                print(f"  [?] {pname}: unknown provider")
                continue
            info = _KNOWN_PROVIDERS[pname]
            key = keys.get(pname, "") or os.environ.get(info["env"], "")
            if not key:
                print(f"  [-] {info['label']:15s} no key configured")
                continue
            ok, msg = _test_provider_key(pname, key)
            icon = "+" if ok else "x"
            print(f"  [{icon}] {info['label']:15s} {msg}")
        return 0

    elif sub == "remove":
        provider = getattr(args, "provider", "").lower()
        if not provider:
            print("Usage: adk keys remove <provider>")
            return 1
        keys = _load_provider_keys()
        if provider in keys:
            del keys[provider]
            _save_provider_keys(keys)
            print(f"  Removed {provider} key")
        else:
            print(f"  No key stored for {provider}")
        return 0

    else:
        # Interactive mode — prompt for each provider
        print("\n  Cloud Provider API Key Setup")
        print("  " + "=" * 40)
        print("  Enter API keys for your cloud providers.")
        print("  Press Enter to skip a provider.\n")

        keys = _load_provider_keys()
        changed = False

        for pname, info in _KNOWN_PROVIDERS.items():
            existing = keys.get(pname, "") or os.environ.get(info["env"], "")
            if existing:
                status = f"(configured: {_mask_key(existing)})"
            else:
                status = "(not set)"

            try:
                val = input(f"  {info['label']} API key {status}: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break

            if val:
                keys[pname] = val
                os.environ[info["env"]] = val
                changed = True
                ok, msg = _test_provider_key(pname, val)
                icon = "+" if ok else "x"
                print(f"    [{icon}] {msg}")
                if _push_key_to_vault(pname, val):
                    print("    Synced to vault")

        if changed:
            _save_provider_keys(keys)
            print(f"\n  Keys saved to {_keys_path()}")

        configured = sum(1 for p in _KNOWN_PROVIDERS if keys.get(p) or os.environ.get(_KNOWN_PROVIDERS[p]["env"]))
        print(f"\n  {configured}/{len(_KNOWN_PROVIDERS)} providers ready")
        return 0


# ── Phase 3: aither routing — inference routing management ─────────────────

def _routing_config_path() -> Path:
    """Find inference_routing.yaml — local ~/.aither/ first, then AitherOS config."""
    local = Path.home() / ".aither" / "inference_routing.yaml"
    if local.exists():
        return local
    # Check AitherOS config
    aitheros = Path(os.environ.get("AITHER_ROOT", "")) / "config" / "inference_routing.yaml"
    if aitheros.exists():
        return aitheros
    # Check relative to this file (ADK might be inside repo)
    for candidate in [
        Path(__file__).resolve().parents[2] / "AitherOS" / "config" / "inference_routing.yaml",
        Path.cwd() / "AitherOS" / "config" / "inference_routing.yaml",
        Path.cwd() / "config" / "inference_routing.yaml",
    ]:
        if candidate.exists():
            return candidate
    return local  # default write location


def _load_routing_config() -> dict:
    import yaml
    p = _routing_config_path()
    if p.exists():
        try:
            with open(p) as f:
                return yaml.safe_load(f) or {}
        except Exception:
            pass
    return {"enabled": False, "intent_routing": {}, "presets": {}}


def _save_routing_config(cfg: dict) -> None:
    import yaml
    p = _routing_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=False)


# Map short intent aliases to config keys
_INTENT_ALIASES = {
    "code": "code_generation",
    "coding": "code_generation",
    "review": "code_review",
    "reasoning": "deep_analysis",
    "analysis": "deep_analysis",
    "planning": "complex_planning",
    "chat": "casual_chat",
    "question": "simple_question",
    "research": "research",
    "search": "web_search",
}

# Map short provider aliases
_PROVIDER_ALIASES = {
    "claude": "anthropic",
    "gpt": "openai",
    "ds": "deepseek",
    "local": "local",
}


#: How long `adk mesh join` waits for tailscale to report Running after `up`.
_MESH_JOIN_SETTLE_S = 30


def _mesh_join_fail(reason: str, retry: str = "adk mesh join", code: int = 2) -> int:
    """One failure shape for `adk mesh join`: exactly why, and the one command to retry."""
    print(f"  Not on the mesh: {reason}", file=sys.stderr)
    print(f"  Retry: {retry}", file=sys.stderr)
    return code


def _mesh_join_signed_in(args) -> int:
    """`adk mesh join` -- the signed-in self-service join, from a terminal or an installer.

    The same chain as the daemon's POST /mesh/join (the desktop's "Join my mesh"):
    Identity issues this account's Headscale key, the node registers on the identity
    spine (which hands back the capability token the Conductor admits), then the
    Conductor onboard + `tailscale up`. `adk mesh onboard` cannot do this on its own:
    it has no tenant, no capability token and no key, so a laptop got a 422/401 or a
    silent fall back to raw WireGuard it has no public UDP port for.

    Exit 0 ONLY when tailscale itself says this device is Running on the mesh's
    tailnet with a tailnet address (adk.mesh.overlay_status); the installers print
    "Joined your mesh" off this exit code, so it is never a registration alone.
    """
    import asyncio
    import platform as _platform
    import time as _time

    import httpx

    from adk import enrollment
    from adk import mesh as _mesh
    from adk.fleet_enroll import _load_node_auth

    hs_url = (getattr(args, "headscale_url", "") or os.getenv("AITHER_HEADSCALE_URL", "")
              or _mesh.DEFAULT_HEADSCALE_URL)
    node_class = default_node_class(getattr(args, "node_class", None))

    def _joined(st: dict) -> int:
        print(f"  Joined your mesh: {st.get('tailnet_ip')} (tailscale {st.get('backend_state')})")
        # Auto-converge N×N SSH trust & ~/.ssh/config on join (fail-soft, never blocks join).
        if not os.getenv("AITHER_SKIP_MESH_SSH_SYNC"):
            try:
                from adk.mesh_ssh import sync_mesh_ssh
                ssh_rep = sync_mesh_ssh(verify_pairs=False)
                if ssh_rep.get("ok"):
                    print(f"  Mesh SSH synced across {ssh_rep.get('reachable_count', 1)} endpoint(s)")
            except Exception:  # noqa: BLE001
                pass
        return 0

    st = _mesh.overlay_status(hs_url)
    if st["joined"]:
        return _joined(st)
    if st["code"] == "tailscale_missing" and not getattr(args, "no_install_client", False):
        # The join installs its own client, as the installers do: telling a signed-in
        # user to go install Tailscale by hand was the step people stopped at.
        print("  Installing the mesh client (Tailscale)...")
        ok, detail = _mesh.install_tailscale()
        print(f"  Tailscale: {detail}")
        if ok:
            # A fresh install's service takes a few seconds to answer `status`.
            settle = _time.monotonic() + 30
            st = _mesh.overlay_status(hs_url)
            while st["code"] in ("tailscale_missing", "tailscale_unreachable") \
                    and _time.monotonic() < settle:
                _time.sleep(2)
                st = _mesh.overlay_status(hs_url)
            if st["joined"]:
                return _joined(st)
    if st["code"] == "tailscale_missing":
        return _mesh_join_fail(
            f"Tailscale is not installed ({_mesh.TAILSCALE_INSTALL_URL}).",
            "install Tailscale, then: adk mesh join", code=3)
    if st["code"] == "other_tailnet":
        return _mesh_join_fail(st["detail"], "tailscale logout ; adk mesh join", code=4)

    from adk.auth import AuthStore
    prof = AuthStore().get_active_profile() or {}
    token = str(prof.get("access_token") or "")
    if not token or prof.get("token_type") == "local" or prof.get("endpoint") == "local":
        return _mesh_join_fail("this device is not signed in to an Aitherium account.",
                               "adk login ; adk mesh join", code=5)
    from adk.server import (
        _remember_node_registration,
        _update_node_record,
        identity_base_for_profile,
    )
    idp = identity_base_for_profile(prof)
    # The node `adk pair`/`adk enroll` registered stays the node: one machine, one entry.
    node_id = (str(_load_node_auth().get("node_id") or "")
               or os.getenv("AITHER_NODE_NAME", "") or _platform.node())
    conductor = (getattr(args, "conductor", "") or os.getenv("AITHER_CONDUCTOR_URL", "")
                 or "https://conductor.aitherium.com").rstrip("/")

    async def _run() -> tuple[int, str]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(f"{idp}/v1/mesh-keys/issue",
                                  headers={"Authorization": f"Bearer {token}"})
        refusal = enrollment.classify_refusal(r.status_code, r.text)
        if refusal:
            return 7, f"the platform refused a mesh key ({refusal['code']}): {refusal.get('hint') or ''}"
        if r.status_code == 401:
            return 5, "this device's sign-in has expired (run: adk login)"
        if r.status_code == 403:
            return 7, "your account has no workspace yet -- create or join one first"
        if r.status_code != 200:
            return 2, f"mesh key issuance failed (HTTP {r.status_code})"
        mesh_key = str((r.json() or {}).get("mesh_key") or "")
        if not mesh_key:
            return 2, "Identity returned no mesh key"
        enroll = await enrollment.rich_enroll(idp, token, node_id, enable_heartbeat=False,
                                              node_class=node_class)
        if not enroll.get("enrolled"):
            refusal = enrollment.classify_refusal(enroll.get("http_status"), enroll.get("body", ""))
            why = (refusal or {}).get("code") or enroll.get("error") or "unknown"
            return 7, f"registering this device failed: {why}"
        _remember_node_registration(node_id, idp, enroll)
        bearer = str(enroll.get("bearer_token") or "")
        if not bearer:
            return 2, "Identity returned no node capability token; the Conductor cannot admit this node"
        try:
            result = await _mesh.join(
                conductor, node_id, role="worker", headscale=True,
                headscale_auth_key=mesh_key, psk=bearer,
                tenant_id=str(enroll.get("tenant_id") or ""), node_class=node_class,
                headscale_url=hs_url, wireguard_fallback=False,
            )
        except (RuntimeError, httpx.HTTPError) as exc:
            # The tunnel needs only Identity's Headscale key; the Conductor's onboard
            # adds the mesh registry record. When the Conductor is slow or one of its
            # backends is down (2026-10-21: a 45 s WireGuard-provision hang turned
            # every laptop join into a ReadTimeout), still bring the tunnel up; the
            # record is re-made by the next `adk mesh join`.
            print(f"  Mesh registry did not answer ({exc.__class__.__name__}); "
                  "joining the tunnel directly.")
            out = await asyncio.to_thread(
                _mesh._tailscale_up, hs_url, mesh_key, f"aither-{node_id}")
            result = {"overlay_ip": "", "tailscale_output": out}
        _update_node_record(overlay_ip=str(result.get("overlay_ip") or ""))
        return 0, str(result.get("tailscale_output") or "")

    try:
        rc, why = asyncio.run(asyncio.wait_for(_run(), timeout=180))
    except asyncio.TimeoutError:
        return _mesh_join_fail("the join timed out after 180s.")
    except (RuntimeError, OSError, ValueError, httpx.HTTPError) as exc:
        return _mesh_join_fail(f"{exc.__class__.__name__}: {str(exc)[:300]}")
    if rc:
        return _mesh_join_fail(why, code=rc)
    # `tailscale up` returning is not the join; the tailnet saying Running is.
    deadline = _time.monotonic() + _MESH_JOIN_SETTLE_S
    while True:
        st = _mesh.overlay_status(hs_url)
        if st["joined"] or _time.monotonic() > deadline:
            break
        _time.sleep(2)
    if st["joined"]:
        return _joined(st)
    detail = st["detail"] + (f" (tailscale said: {why[:200]})" if why else "")
    return _mesh_join_fail(detail, code=6)


def _mesh_status(args) -> int:
    """`adk mesh status` -- is this device on the mesh's tailnet right now."""
    import json as _json

    from adk import mesh as _mesh

    st = _mesh.overlay_status(getattr(args, "headscale_url", "") or None)
    if getattr(args, "json", False):
        print(_json.dumps(st))
    else:
        mark = "joined" if st["joined"] else f"not joined ({st['code']})"
        print(f"  Mesh: {mark}")
        print(f"  {st['detail']}")
    return 0 if st["joined"] else 1


def cmd_mesh(args) -> int:
    """Manage AitherMesh overlay and A2A operations."""
    import asyncio

    sub = getattr(args, "mesh_command", None)

    if sub == "join":
        return _mesh_join_signed_in(args)
    if sub == "status":
        return _mesh_status(args)
    if sub == "router":
        try:
            from adk.mesh_router import run as _router_run
            return _router_run(args)
        except ImportError as exc:
            print(f"adk mesh router is unavailable in this build: {exc}", file=sys.stderr)
            return 1
    if sub == "lend":
        from adk.mesh_lend import cmd_lend
        return cmd_lend(args)
    if sub == "worker":
        from adk.mesh_worker import cmd_worker
        return cmd_worker(args)
    if sub == "roster":
        from adk.commands.roster_gate import cmd_mesh_roster
        return cmd_mesh_roster(args)

    if sub == "onboard":
        async def _onboard():
            from adk.mesh import join, _resolve_conductor_url

            conductor = getattr(args, "conductor", None)
            if not conductor:
                print("ERROR: --conductor required (or set AITHER_CONDUCTOR_URL)")
                return 1

            # Resolve internal hostname fallback to public endpoint
            conductor = _resolve_conductor_url(conductor)
            node_id = getattr(args, "node_id", "") or None
            role = getattr(args, "role", "worker")
            external_ip = getattr(args, "external_ip", "") or None
            headscale = getattr(args, "headscale", False)

            try:
                report = await join(
                    conductor_url=conductor,
                    node_id=node_id,
                    role=role,
                    external_ip=external_ip,
                    headscale=headscale,
                )
                print("\n  Mesh Onboard Complete")
                print("  " + "=" * 50)
                print(f"  Node ID:      {report.get('node_id', 'unknown')}")
                print(f"  Overlay IP:   {report.get('overlay_ip', 'unknown')}")
                print(f"  Transport:    {report.get('transport', 'unknown')}")
                if report.get("transport") == "wireguard":
                    print(f"  Interface:    {report.get('iface', 'unknown')}")
                    print(f"  Handshake:    {'OK' if report.get('handshake') else 'pending'}")
                elif report.get("transport") == "headscale":
                    print(f"  Hostname:     {report.get('hostname', 'unknown')}")
                print()
                return 0
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 1

        return asyncio.run(_onboard())

    elif sub == "ls":
        async def _ls():
            import json

            mesh_url = getattr(args, "mesh_url", None)
            fmt = getattr(args, "format", "table")

            if not mesh_url:
                print("ERROR: --mesh-url required (or set AITHER_MESH_URL)")
                return 1

            # A container-less remote node can't resolve the internal
            # 'aitheros-aithernet' name — the peer directory is reached over the
            # WireGuard overlay via mesh-core, not a public host. Degrade with a
            # clear instruction instead of a raw DNS crash.
            from adk.mesh import _resolve_mesh_url
            resolved = _resolve_mesh_url(mesh_url)
            if resolved is None:
                print(
                    "ERROR: cannot reach the mesh directory at "
                    f"'{mesh_url}' (internal name doesn't resolve from this box).\n"
                    "  The peer directory is served over the WireGuard overlay by "
                    "mesh-core, not a public endpoint. Either:\n"
                    "    1. run 'adk mesh onboard' first to join the overlay, or\n"
                    "    2. pass --mesh-url https://<mesh-core-overlay-ip>:8125 "
                    "(or set AITHER_AITHERNET_URL/AITHER_MESH_URL).")
                return 1
            mesh_url = resolved

            try:
                import httpx
                from adk import mesh_directory
                from adk.mesh import _headers, _verify

                # The public default has no peer directory behind it (it is the MCP
                # gateway): a signed-in machine reads its ACCOUNT's node registry with
                # the login session; mesh-core on the overlay serves /nodes for the
                # PSK. mesh_directory picks the registry and the credential
                # (2026-11-12: the old one-size request was a 401 for everyone).
                async with httpx.AsyncClient(timeout=10.0, verify=_verify()) as c:
                    got = await mesh_directory.fetch(
                        mesh_url, _headers(None),
                        lambda url, headers: c.get(url, headers=headers))
                if not got["ok"]:
                    print(f"ERROR: {got['error']}", file=sys.stderr)
                    return 1
                nodes = got["nodes"]
                if fmt != "json":
                    print()
                    print(f"  Registry: {got['registry']}")

                if fmt == "json":
                    print(json.dumps(nodes, indent=2))
                else:
                    # Table format
                    print("\n  Mesh Peers")
                    print("  " + "=" * 80)
                    if not nodes:
                        print("  (no peers connected)")
                    else:
                        print(f"  {'Node ID':<20} {'Overlay IP':<16} {'Role':<12} {'A2A Services':<20}")
                        print("  " + "-" * 80)
                        for node in nodes:
                            node_id = node.get("node_id", "unknown")[:20]
                            overlay_ip = node.get("overlay_ip", node.get("aithernet_ip", "?"))
                            role = node.get("role", "?")[:12]
                            services = ", ".join(node.get("services", [])[:2])
                            print(f"  {node_id:<20} {overlay_ip:<16} {role:<12} {services:<20}")
                    print()
                return 0
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 1

        return asyncio.run(_ls())

    elif sub == "provide":
        async def _provide():
            from adk.mesh_provider import provide

            inference_url = getattr(args, "inference_url", "").strip()
            model = getattr(args, "model", "").strip()
            peer_id = getattr(args, "peer_id", "").strip() or None
            tenant_id = getattr(args, "tenant_id", "").strip() or None
            wait = getattr(args, "wait", 30)
            strata_url = getattr(args, "strata_url", "").strip() or None
            conductor_url = getattr(args, "conductor_url", "").strip() or None
            auth_token = getattr(args, "auth_token", "").strip() or None

            if not inference_url or not model:
                print("ERROR: --inference-url and --model are required")
                return 1

            try:
                report = await provide(
                    inference_url=inference_url,
                    inference_model=model,
                    peer_id=peer_id,
                    tenant_id=tenant_id,
                    wait_seconds=wait,
                    strata_url=strata_url,
                    conductor_url=conductor_url,
                    auth_token=auth_token,
                )

                # Print report
                print("\n  AitherNet Provider Setup")
                print("  " + "=" * 60)

                for step in report.get("steps", []):
                    step_name = step.get("step", "unknown").upper()
                    if step.get("ok"):
                        print(f"  [OK] {step_name}")
                    else:
                        print(f"  [FAIL] {step_name}: {step.get('error', 'unknown error')}")

                if report.get("message"):
                    print(f"\n  {report['message']}")

                if report.get("next_action"):
                    print(f"\n  Next Step:\n{report['next_action']}")

                print()
                return 0 if report.get("ok") else 1
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 1

        return asyncio.run(_provide())

    elif sub == "serve":
        async def _serve():
            from adk import mesh_serve

            role = getattr(args, "role", "plan")
            dry_run = not getattr(args, "execute", False)
            try:
                if role == "plan":
                    plan = mesh_serve.serve_plan(
                        getattr(args, "nodes", ""), quant=getattr(args, "quant", "auto")
                    )
                    print("\n  Kimi-K3 Mesh Split Plan")
                    print("  " + "=" * 60)
                    print(f"  Quant:        {plan['quant']} "
                          f"({plan['download_gb']}GB download)")
                    print(f"  Pool:         {plan['pool_total_gb']:.0f}GB "
                          f"(need {plan['required_gb']}GB)")
                    def _nid(n):
                        # plan entries are NodeBudget objects (or dicts in tests)
                        if isinstance(n, dict):
                            return n.get("node_id", "?"), n.get("host", "?")
                        return getattr(n, "node_id", "?"), getattr(n, "host", "?")

                    cid, chost = _nid(plan["coordinator"])
                    print(f"  Coordinator:  {cid} ({chost})")
                    for backend in plan["rpc_backends"]:
                        bid, bhost = _nid(backend)
                        print(f"  RPC backend:  {bid} ({bhost})")
                    for skipped in plan.get("skipped_nodes", []):
                        sid, _ = _nid(skipped)
                        print(f"  Skipped:      {sid}")
                    print(f"  Tensor split: {plan['tensor_split']}")
                    print(f"\n  {plan['note']}\n")
                    return 0
                if role == "rpc-backend":
                    report = mesh_serve.serve_rpc_backend(
                        bind=getattr(args, "bind", ""),
                        build_dir=getattr(args, "build_dir", "unsloth-llamacpp"),
                        dry_run=dry_run,
                    )
                elif role == "coordinator":
                    report = await mesh_serve.serve_coordinator(
                        nodes_spec=getattr(args, "nodes", ""),
                        backends=getattr(args, "backends", ""),
                        quant=getattr(args, "quant", "auto"),
                        model_dir=getattr(args, "model_dir", "kimi-k3-model"),
                        build_dir=getattr(args, "build_dir", "unsloth-llamacpp"),
                        bind=getattr(args, "bind", "") or "127.0.0.1",
                        dry_run=dry_run,
                        advertise=not getattr(args, "no_advertise", False),
                        tenant_id=getattr(args, "tenant_id", "").strip() or None,
                    )
                else:
                    print(f"ERROR: unknown role {role}")
                    return 1
                print(json.dumps(report, indent=2, default=str))
                if dry_run:
                    print("\n  (dry-run — re-run with --execute to act)")
                return 0
            except (ValueError, RuntimeError, NotImplementedError) as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 1

        return asyncio.run(_serve())

    elif sub == "federation-token":
        async def _fed_token():
            from adk.mesh_provider import _get_auth_token, _resolve_peer_id, federation_token

            peer_id = getattr(args, "peer_id", "").strip() or None
            conductor_url = getattr(args, "conductor_url", "").strip() or None
            auth_token = getattr(args, "auth_token", "").strip() or _get_auth_token()

            if not peer_id:
                try:
                    peer_id = await _resolve_peer_id()
                except RuntimeError as e:
                    print(f"ERROR: {e}", file=sys.stderr)
                    return 1
            try:
                kwargs = {"peer_id": peer_id, "auth_token": auth_token}
                if conductor_url:
                    kwargs["conductor_url"] = conductor_url
                result = await federation_token(**kwargs)
                if result.get("ok"):
                    print("  [OK] federation node token minted (shown ONCE — store it now):")
                    print(f"       AITHER_NODE_TOKEN={result.get('node_token', '')}")
                    print(f"       AITHERNET_NODE_SLUG={result.get('node_slug', peer_id)}")
                    print(f"       expires in {result.get('expires_in_days')} days")
                    return 0
                print(f"  [FAIL] {result.get('error', 'unknown error')}")
                return 1
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 1

        return asyncio.run(_fed_token())

    elif sub == "leave":
        async def _leave():
            from adk.mesh_provider import _get_auth_token, _resolve_peer_id, leave_pool

            peer_id = getattr(args, "peer_id", "").strip() or None
            conductor_url = getattr(args, "conductor_url", "").strip() or None
            auth_token = getattr(args, "auth_token", "").strip() or _get_auth_token()

            if not peer_id:
                try:
                    peer_id = await _resolve_peer_id()
                except RuntimeError as e:
                    print(f"ERROR: {e}", file=sys.stderr)
                    return 1
            try:
                kwargs = {"peer_id": peer_id, "auth_token": auth_token}
                if conductor_url:
                    kwargs["conductor_url"] = conductor_url
                result = await leave_pool(**kwargs)
                if result.get("ok"):
                    print(f"  [OK] left the community pool "
                          f"(backend {result.get('backend_name', '')} drained)")
                    return 0
                print(f"  [FAIL] {result.get('error', 'unknown error')}")
                return 1
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 1

        return asyncio.run(_leave())

    elif sub == "flux-node":
        async def _flux_node():
            from adk.mesh_provider import flux_node

            flux_image = getattr(args, "flux_image", "").strip() \
                or "ghcr.io/aitherium/mesh-agent:latest"
            flux_port = getattr(args, "flux_port", 8117)
            mesh_src = getattr(args, "mesh_src", "").strip() \
                or "/opt/aitheros/mesh-src"
            node_id = getattr(args, "node_id", "").strip() or None
            aither_internal_secret = getattr(args, "aither_internal_secret",
                                             "").strip() or None

            try:
                result = await flux_node(
                    flux_image=flux_image,
                    flux_port=flux_port,
                    mesh_src=mesh_src,
                    node_id=node_id,
                    aither_internal_secret=aither_internal_secret,
                )

                print("\n  Flux Event-Plane Listener")
                print("  " + "=" * 60)

                if result.get("ok"):
                    print(f"  [OK] {result['message']}")
                    print(f"  Container: {result.get('container', 'aither-flux')}")
                    print(f"  Port:      {result.get('port', flux_port)}")
                    print(f"  Node ID:   {result.get('node_id', node_id)}")
                    if result.get("output"):
                        print("\n  Startup output:")
                        for line in result["output"].split("\n"):
                            print(f"    {line}")
                    print()
                    return 0
                else:
                    print(f"  [FAIL] {result.get('error', 'unknown error')}")
                    if result.get("details"):
                        print(f"\n  Details:\n{result['details']}")
                    print()
                    return 1
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 1

        return asyncio.run(_flux_node())

    elif sub == "create":
        async def _create():
            import json as _json
            import httpx
            from adk.mesh import _resolve_conductor_url, _verify

            name = getattr(args, "name", "").strip()
            tenant_id = getattr(args, "tenant_id", "").strip()
            discoverable = bool(getattr(args, "discoverable", False))
            federation_role = getattr(args, "federation_role", "standalone")
            conductor = getattr(args, "conductor_url", "").strip() or os.getenv("AITHER_CONDUCTOR_URL", "")
            auth_token = getattr(args, "auth_token", "").strip()

            if not name:
                print("ERROR: --name required")
                return 1
            if not conductor:
                print("ERROR: --conductor-url required (or set AITHER_CONDUCTOR_URL)")
                return 1
            # Bearer resolution: flag -> env -> ~/.aither/config.json (never fabricate).
            if not auth_token:
                auth_token = os.getenv("AITHER_AUTH_TOKEN", "").strip()
            if not auth_token:
                try:
                    cfg = os.path.expanduser("~/.aither/config.json")
                    if os.path.exists(cfg):
                        with open(cfg) as f:
                            auth_token = (_json.load(f).get("auth_token") or "").strip()
                except Exception:  # noqa: BLE001
                    auth_token = ""
            if not auth_token:
                print("ERROR: no auth token — a mesh is created under YOUR authenticated tenant, "
                      "never anonymously. Set AITHER_AUTH_TOKEN, pass --auth-token, or run 'adk auth'.")
                return 1
            if not tenant_id:
                print("ERROR: --tenant-id required (or set AITHER_TENANT_ID) — verified against "
                      "your token (fail-closed; you can only create under your own tenant).")
                return 1

            conductor = _resolve_conductor_url(conductor)
            payload = {"tenant_id": tenant_id, "name": name,
                       "discoverable": discoverable, "federation_role": federation_role}
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {auth_token}"}
            try:
                async with httpx.AsyncClient(verify=_verify()) as client:
                    r = await client.post(f"{conductor}/v1/mesh/create", json=payload,
                                          headers=headers, timeout=45.0)
            except Exception as e:
                print(f"ERROR: could not reach conductor at {conductor}: {e}", file=sys.stderr)
                return 1
            if r.status_code != 200:
                print(f"ERROR: mesh create failed ({r.status_code}): {r.text[:300]}", file=sys.stderr)
                return 1
            rep = r.json()
            print("\n  AitherNet Mesh Created")
            print("  " + "=" * 55)
            print(f"  Mesh ID:       {rep.get('mesh_id','')}")
            print(f"  Name:          {rep.get('name','')}")
            print(f"  Tenant:        {rep.get('tenant_id','')}")
            print(f"  Overlay CIDR:  {rep.get('cidr','')}")
            print(f"  Headscale key: {'issued' if rep.get('headscale_key_issued') else 'not issued'}")
            print(f"  Discoverable:  {rep.get('discoverable', False)}")
            print(f"  ACL entry:     {'applied' if rep.get('acl_tenant_entry_applied') else 'skipped'}")
            for step in rep.get("next_steps", []):
                print(f"    -> {step}")
            print()
            return 0

        return asyncio.run(_create())

    elif sub == "link":
        async def _link():
            import json as _json
            import httpx
            from adk.mesh import _resolve_conductor_url, _verify

            action = getattr(args, "link_action", "") or ""
            tenant_id = getattr(args, "tenant_id", "").strip()
            conductor = getattr(args, "conductor_url", "").strip() or os.getenv("AITHER_CONDUCTOR_URL", "")
            auth_token = getattr(args, "auth_token", "").strip()
            if not conductor:
                print("ERROR: --conductor-url required (or set AITHER_CONDUCTOR_URL)")
                return 1
            # Bearer resolution: flag -> env -> ~/.aither/config.json (never fabricate).
            if not auth_token:
                auth_token = os.getenv("AITHER_AUTH_TOKEN", "").strip()
            if not auth_token:
                try:
                    cfg = os.path.expanduser("~/.aither/config.json")
                    if os.path.exists(cfg):
                        with open(cfg) as f:
                            auth_token = (_json.load(f).get("auth_token") or "").strip()
                except Exception:  # noqa: BLE001
                    auth_token = ""
            if not auth_token:
                print("ERROR: no auth token — mesh links act under YOUR authenticated tenant. "
                      "Set AITHER_AUTH_TOKEN, pass --auth-token, or run 'adk auth'.")
                return 1
            if not tenant_id:
                print("ERROR: --tenant-id required (or set AITHER_TENANT_ID).")
                return 1

            conductor = _resolve_conductor_url(conductor)
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {auth_token}"}
            try:
                async with httpx.AsyncClient(verify=_verify()) as client:
                    if action == "request":
                        src = getattr(args, "source_mesh", "").strip()
                        tgt = getattr(args, "target_mesh", "").strip()
                        if not src or not tgt:
                            print("ERROR: --source-mesh and --target-mesh required")
                            return 1
                        r = await client.post(
                            f"{conductor}/v1/mesh/link/request",
                            json={"tenant_id": tenant_id, "source_mesh": src, "target_mesh": tgt},
                            headers=headers, timeout=45.0)
                    elif action == "approve":
                        lid = getattr(args, "link_id", "").strip()
                        if not lid:
                            print("ERROR: --link-id required")
                            return 1
                        r = await client.post(
                            f"{conductor}/v1/mesh/link/approve",
                            json={"tenant_id": tenant_id, "link_id": lid},
                            headers=headers, timeout=45.0)
                    elif action == "revoke":
                        lid = getattr(args, "link_id", "").strip()
                        if not lid:
                            print("ERROR: --link-id required")
                            return 1
                        r = await client.post(
                            f"{conductor}/v1/mesh/link/revoke",
                            json={"tenant_id": tenant_id, "link_id": lid},
                            headers=headers, timeout=45.0)
                    elif action == "list":
                        r = await client.get(
                            f"{conductor}/v1/mesh/link/list",
                            params={"tenant_id": tenant_id}, headers=headers, timeout=45.0)
                    else:
                        print("Usage: adk mesh link [request|approve|revoke|list]")
                        return 1
            except Exception as e:
                print(f"ERROR: could not reach conductor at {conductor}: {e}", file=sys.stderr)
                return 1
            if r.status_code != 200:
                print(f"ERROR: mesh link {action} failed ({r.status_code}): {r.text[:300]}", file=sys.stderr)
                return 1
            rep = r.json()
            if action == "list":
                links = rep.get("links", [])
                print(f"\n  Mesh Links ({len(links)})")
                print("  " + "=" * 55)
                for lk in links:
                    print(f"  {lk.get('link_id','')}  {lk.get('status','')}  "
                          f"{lk.get('source_mesh','')} -> {lk.get('target_mesh','')}")
                print()
            else:
                print(f"\n  Mesh link {action}: {rep.get('status', rep)}")
                if rep.get("link_id"):
                    print(f"  Link ID: {rep.get('link_id')}")
                print()
            return 0

        return asyncio.run(_link())

    elif sub == "ssh-sync":
        import json as _json
        from adk.mesh_ssh import sync_mesh_ssh

        try:
            rep = sync_mesh_ssh(
                namespace=(getattr(args, "namespace", "") or "").strip() or None,
                peers_only=list(getattr(args, "peer", None) or []) or None,
                extra_users=list(getattr(args, "user", None) or []) or None,
                explicit_identity=(getattr(args, "identity", "") or "").strip(),
                add_keys=list(getattr(args, "add_key", None) or []) or None,
                ensure_peer_keys=not bool(getattr(args, "no_peer_keys", False)),
                write_config=not bool(getattr(args, "no_config", False)),
                verify=not bool(getattr(args, "no_verify", False)),
                dry_run=bool(getattr(args, "dry_run", False)),
                port=int(getattr(args, "port", 22) or 22),
            )
        except Exception as exc:
            print(f"ERROR: mesh ssh-sync failed: {exc}", file=sys.stderr)
            return 1

        if getattr(args, "json", False):
            print(_json.dumps(rep, indent=2))
            return 0 if rep.get("ok") else 1

        mode = "DRY-RUN" if rep.get("dry_run") else ("OK" if rep.get("ok") else "PARTIAL")
        print(f"\n  AitherMesh SSH Sync [{mode}]  (namespace: {rep.get('namespace')})")
        print("  " + "=" * 64)
        s = rep.get("self", {})
        print(f"  Self: {s.get('hostname')} ({s.get('ip')})  user={s.get('ssh_user')}  keys_in_mesh={rep.get('keys_in_mesh')}")
        for r in rep.get("sync", []):
            tag = "OK" if r.get("ok") else "FAIL"
            print(f"  [{tag}] {r.get('hostname'):<22} {r.get('ip'):<14} user={r.get('user'):<8} +{r.get('keys_added', 0)} keys  config={r.get('config')}")
        for p in rep.get("peers", []):
            if p.get("status") in ("no-sshd", "offline"):
                print(f"  [SKIP] {p.get('hostname'):<21} {p.get('ip'):<14} ({p.get('status')}: {p.get('detail')})")
        if rep.get("verify_matrix"):
            print("\n  N×N Live SSH Matrix:")
            for m in rep["verify_matrix"]:
                tag = "PASS" if m.get("ok") else "FAIL"
                print(f"    [{tag}] {m.get('from')} -> {m.get('to')}  ({m.get('detail')})")
        if rep.get("needs_bootstrap"):
            print("\n  Peers needing one-time bootstrap:")
            for p in rep["needs_bootstrap"]:
                print(f"    - {p.get('hostname')} ({p.get('ip')}): {p.get('detail')}")
            if rep.get("bootstrap_command"):
                print("\n  Run once on the un-bootstrapped peer, then re-run `adk mesh ssh-sync`:")
                print(f"    {rep['bootstrap_command']}")
        print()
        return 0 if rep.get("ok") else 1

    elif sub == "pxe":
        from adk import mesh_pxe as _mp
        p_action = getattr(args, "pxe_action", None) or "doctor"
        iface = getattr(args, "iface", "") or ""
        mode = getattr(args, "mode", "direct") or "direct"
        subnet = getattr(args, "subnet", _mp.DEFAULT_SUBNET) or _mp.DEFAULT_SUBNET
        http_port = int(getattr(args, "http_port", _mp.DEFAULT_HTTP_PORT) or _mp.DEFAULT_HTTP_PORT)
        state_dir = Path(getattr(args, "state_dir", "") or str(_mp.DEFAULT_STATE_DIR))
        nat_opt = getattr(args, "nat", None)
        try:
            if p_action == "serve":
                return _mp.serve_pxe(
                    iface=iface,
                    mode=mode,
                    subnet=subnet,
                    http_port=http_port,
                    state_dir=state_dir,
                    nat=nat_opt,
                )
            elif p_action == "ui":
                return _mp.serve_ui(
                    port=int(getattr(args, "ui_port", 8142) or 8142),
                    state_dir=state_dir,
                    open_app=bool(getattr(args, "open", False)),
                )
            elif p_action == "enable":
                rep = _mp.enable_pxe_service(
                    iface=iface,
                    mode=mode,
                    subnet=subnet,
                    http_port=http_port,
                    state_dir=state_dir,
                    nat=True if nat_opt is None else bool(nat_opt),
                )
            elif p_action == "disable":
                rep = _mp.disable_pxe_service()
            elif p_action == "status":
                rep = _mp.pxe_status()
            else:
                rep = _mp.doctor(state_dir=state_dir, iface=iface)
        except Exception as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"adk mesh pxe {p_action}: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(rep, indent=2))
        return 0 if rep.get("ok", True) else 1

    elif sub == "bridge":
        from adk import mesh_bridge as _mb
        b_action = getattr(args, "bridge_action", None) or "status"
        relay_url = getattr(args, "relay_url", "") or _mb.DEFAULT_RELAY_URL
        cfg_arg = getattr(args, "config", "") or ""
        cfg_path = Path(cfg_arg) if cfg_arg else None
        try:
            if b_action == "enable":
                rep = _mb.enable_headscale_bridge(config_path=cfg_path, relay_url=relay_url)
            elif b_action == "disable":
                rep = _mb.disable_headscale_bridge()
            elif b_action == "run":
                target = getattr(args, "target", "") or "headscale"
                argv = ["--target", target, "--relay-url", relay_url]
                if cfg_arg:
                    argv += ["--config", cfg_arg]
                if getattr(args, "stdio", False):
                    argv.append("--stdio")
                else:
                    argv += ["--listen", getattr(args, "listen", "") or "127.0.0.1:443"]
                return _mb.main(argv)
            else:
                rep = _mb.bridge_status(relay_url=relay_url)
        except Exception as exc:
            print(f"ERROR: adk mesh bridge {b_action} failed: {exc}", file=sys.stderr)
            return 1
        if getattr(args, "json", False):
            import json as _json
            print(_json.dumps(rep, indent=2))
        else:
            print(f"  Service:   {rep.get('service')} ({rep.get('unit_source')})")
            print(f"  Relay:     {rep.get('relay_url')}")
            print(f"  Headscale: {rep.get('headscale_host')} healthy={rep.get('headscale_healthy')} pinned={rep.get('hosts_pinned')}")
            print(f"  Tailscale: {rep.get('tailscale_ip') or 'connecting...'}")
        return 0 if (b_action == "disable" or rep.get("ok")) else 1

    else:
        print("Usage: adk mesh [join|status|onboard|ls|provide|create|link|ssh-sync|bridge]")
        return 1


def cmd_volunteer(args) -> int:
    """Volunteer embedding compute for DGG community."""
    import asyncio

    sub = getattr(args, "volunteer_command", None)

    if sub == "enroll":
        async def _enroll():
            from adk.commands.volunteer import enroll
            await enroll(args)
            return 0
        return asyncio.run(_enroll())

    elif sub == "serve":
        async def _serve():
            from adk.commands.volunteer import serve
            await serve(args)
            return 0
        return asyncio.run(_serve())

    elif sub == "start":
        async def _start():
            from adk.commands.volunteer import start
            await start(args)
            return 0
        return asyncio.run(_start())

    elif sub == "status":
        async def _status():
            from adk.commands.volunteer import status
            await status(args)
            return 0
        return asyncio.run(_status())

    else:
        print("Usage: adk volunteer [enroll|serve|start|status]")
        return 1


def cmd_routing(args):
    """Manage per-intent model routing."""
    sub = getattr(args, "routing_command", None)

    if sub == "preset":
        preset_name = getattr(args, "preset_name", "")
        if not preset_name:
            print("Usage: adk routing preset <budget|balanced|quality>")
            return 1

        cfg = _load_routing_config()
        presets = cfg.get("presets", {})
        if preset_name not in presets:
            print(f"Unknown preset: {preset_name}")
            print(f"Available: {', '.join(presets.keys())}")
            return 1

        preset = presets[preset_name]
        desc = preset.get("description", "")
        print(f"\n  Applying preset: {preset_name}")
        if desc:
            print(f"  {desc}")

        # Apply preset to intent routing
        routing = cfg.get("intent_routing", {})
        dp = preset.get("default_provider", "local")
        df = preset.get("default_fallback", "")
        rp = preset.get("reasoning_provider", "")
        rm = preset.get("reasoning_model", "")

        # Update quick intents to use default provider
        for intent in ("casual_chat", "simple_question", "web_search"):
            if intent not in routing:
                routing[intent] = {}
            routing[intent]["provider"] = dp
            if df:
                routing[intent]["fallback_provider"] = df

        # Update reasoning intents
        for intent in ("deep_analysis", "complex_planning"):
            if rp:
                if intent not in routing:
                    routing[intent] = {}
                routing[intent]["provider"] = rp
                if rm:
                    routing[intent]["model"] = rm

        cfg["intent_routing"] = routing
        cfg["enabled"] = True
        _save_routing_config(cfg)

        # Also save to ADK config for backend selection
        save_data = {"routing_preset": preset_name}
        if rp and rm:
            save_data["reasoning_backend"] = rp
            save_data["reasoning_model"] = rm
        save_saved_config(save_data)

        print(f"  Routing preset '{preset_name}' applied and enabled")
        return 0

    elif sub == "set":
        intent_alias = getattr(args, "intent", "")
        provider_alias = getattr(args, "provider", "")
        model = getattr(args, "model", None)
        if not intent_alias or not provider_alias:
            print("Usage: adk routing set <intent> <provider> [--model MODEL]")
            return 1

        intent_key = _INTENT_ALIASES.get(intent_alias, intent_alias)
        provider_key = _PROVIDER_ALIASES.get(provider_alias, provider_alias)

        cfg = _load_routing_config()
        routing = cfg.get("intent_routing", {})
        if intent_key not in routing:
            routing[intent_key] = {}
        routing[intent_key]["provider"] = provider_key
        if model:
            routing[intent_key]["model"] = model

        cfg["intent_routing"] = routing
        cfg["enabled"] = True
        _save_routing_config(cfg)
        print(f"  {intent_key} -> {provider_key}" + (f" ({model})" if model else ""))
        return 0

    elif sub == "reset":
        cfg = _load_routing_config()
        cfg["enabled"] = False
        _save_routing_config(cfg)
        print("  Intent routing disabled — using effort-based defaults")
        return 0

    else:
        # Show current routing
        cfg = _load_routing_config()
        enabled = cfg.get("enabled", False)
        routing = cfg.get("intent_routing", {})

        print(f"\nInference Routing {'(ACTIVE)' if enabled else '(disabled — effort-based)'}")
        print("=" * 55)

        if not routing:
            print("  No intent overrides configured.")
            print("  Use 'adk routing preset balanced' to get started.")
        else:
            for intent, config in sorted(routing.items()):
                provider = config.get("provider", "?")
                model = config.get("model", "")
                fb = config.get("fallback_provider", "")
                line = f"  {intent:25s} -> {provider}"
                if model:
                    line += f" ({model})"
                if fb:
                    line += f"  [fallback: {fb}]"
                print(line)

        presets = cfg.get("presets", {})
        if presets:
            print(f"\n  Presets: {', '.join(presets.keys())}")
        print(f"\n  Config: {_routing_config_path()}")
        return 0


# ── Phase 3.5: adk grid — manage grid distributed infrastructure ──────────

_GRID_CONFIG_STRATA_PATH = "grid/config.json"


def _grid_node_count(grid_nodes: dict) -> int:
    """Nodes in the grid, the local orchestrator included (it is node 1)."""
    return 1 + (1 if grid_nodes.get("reasoning") else 0) + len(grid_nodes.get("cluster") or [])


def _grid_node_limit_refusal(grid_nodes: dict, role: str, host: str) -> str:
    """Return a refusal message when adding *host* exceeds the licensed node limit.

    Replacing the reasoning node or re-adding a known cluster host adds no node,
    so it is never refused. Empty string == allowed.
    """
    from adk.licensing import get_license_manager

    if role == "reasoning":
        adds = 0 if grid_nodes.get("reasoning") else 1
    else:
        known = {n.get("host") for n in (grid_nodes.get("cluster") or [])}
        adds = 0 if host in known else 1
    if not adds:
        return ""
    plan = get_license_manager().grid_plan()
    if plan.max_nodes < 0:
        return ""
    after = _grid_node_count(grid_nodes) + adds
    if after <= plan.max_nodes:
        return ""
    return (
        f"  {plan.name} allows {plan.max_nodes} nodes (this machine included); "
        f"adding {host} would make {after}.\n"
        "  Upgrade: adk upgrade grid-pro (10 nodes) or adk upgrade grid-enterprise (unlimited)"
    )


def _grid_purchased_plan(manager=None):
    """The paid Grid plan this licence actually carries, or None.

    Read from the licence's ``packs`` (the SKUs a checkout minted), not from
    ``grid_plan()``: with enforcement off that resolves to Enterprise for every
    install, and a post-purchase nudge must fire only on a real purchase.
    """
    from adk.licensing import GRID_PLANS, GRID_SKU_ALIASES, GRID_STARTER_SKU, get_license_manager

    lm = manager or get_license_manager()
    best = None
    for sku in getattr(lm.license, "packs", None) or []:
        canonical = GRID_SKU_ALIASES.get(str(sku), str(sku))
        plan = GRID_PLANS.get(canonical)
        if plan is None or canonical == GRID_STARTER_SKU:
            continue
        if best is None or plan.rank > best.rank:
            best = plan
    return best


def _grid_post_purchase_steps(saved: dict | None = None, manager=None) -> list:
    """Post-purchase wizard lines: a Grid plan was bought but no grid is deployed.

    Empty when the licence carries no paid Grid SKU, or when this machine
    already runs the grid profile (``adk deploy grid`` saves it).
    """
    plan = _grid_purchased_plan(manager)
    if plan is None:
        return []
    saved = saved if saved is not None else load_saved_config()
    if (saved or {}).get("profile") == "grid_distributed":
        return []
    limit = "unlimited nodes" if plan.max_nodes < 0 else f"up to {plan.max_nodes} nodes"
    return [
        f"  {plan.name} is active on this licence ({limit}).",
        "  Next: adk deploy grid              # GPU orchestrator + routing config",
        "        adk grid add reasoning <ip>  # then add your Mac / CPU nodes",
    ]


def cmd_grid(args) -> int:
    """Manage grid distributed inference nodes."""
    import asyncio

    sub = getattr(args, "grid_command", None)
    if sub == "join":
        from adk.pool_role import run as _pool_role_run
        return _pool_role_run(args)
    saved = load_saved_config()

    # Grid config lives under a "grid_nodes" key in ~/.aither/config.json
    grid_nodes = saved.get("grid_nodes", {})
    # grid_nodes = { "reasoning": {"host": "...", "port": 8121, "model": "..."},
    #                "cluster": [{"host": "...", "port": 8121, "model": "..."}] }

    if sub == "status" or sub is None:
        from adk import _attention as att
        from adk.grid_status import collect_grid_status, grid_next_action, render_grid_health

        # Probe first: line 1 is the action the probe results call for.
        health = collect_grid_status(saved, grid_nodes)
        print(att.next_line(grid_next_action(health)))
        print("Grid Topology")

        # Primary (local GPU)
        backend = saved.get("backend", "")
        base_url = saved.get("base_url", "")
        model = saved.get("model", "")
        if backend:
            print(f"  [GPU]     {base_url or 'auto-detect':30s}  {model or 'auto'}")
        else:
            print("  [GPU]     not configured (run: adk deploy grid)")

        # Reasoning node
        r_node = grid_nodes.get("reasoning")
        r_url = saved.get("reasoning_url", "")
        r_model = saved.get("reasoning_model", "")
        if r_node:
            r_display = f"{r_node['host']}:{r_node.get('port', 8121)}"
            print(f"  [reason]  {r_display:30s}  {r_node.get('model', r_model or 'auto')}")
        elif r_url:
            print(f"  [reason]  {r_url:30s}  {r_model or 'auto'}")
        else:
            print("  [reason]  not configured (run: adk grid add reasoning <ip>)")

        # Cluster nodes
        c_nodes = grid_nodes.get("cluster", [])
        c_url = saved.get("cluster_url", "")
        c_model = saved.get("cluster_model", "")
        if c_nodes:
            shown_c, hidden_c = att.cap(c_nodes, show_all=bool(getattr(args, "all", False)))
            for i, node in enumerate(shown_c):
                c_display = f"{node['host']}:{node.get('port', 8121)}"
                print(att.fit(f"  [cpu.{i}]   {c_display:30s}  "
                              f"{node.get('model', c_model or 'auto')}"))
            if hidden_c:
                print(att.more_line(hidden_c, "adk grid status --all"))
        elif c_url:
            print(f"  [cpu.0]   {c_url:30s}  {c_model or 'auto'}")
        else:
            print("  [cpu]     not configured (run: adk grid add cluster <ip>)")

        # Auth status
        print()
        api_key = saved.get("api_key", "")
        tenant = saved.get("tenant_id", "")
        username = saved.get("username", "")
        if api_key:
            print(f"  Auth:     {username or 'logged in'} (tenant: {tenant or 'default'})")
            print("  Sync:     adk grid sync → api.aitherium.com")
        else:
            print("  Account:  none (everything works locally without one)")
            print("  Optional: adk login → free account, enables config sync across machines")
            print("            https://api.aitherium.com/signup")

        # Health of all nodes (probed above, before line 1 was printed)
        print()
        print(f"Health ({health['healthy']}/{health['total']} healthy)")
        for line in render_grid_health(health, show_all=bool(getattr(args, "all", False))):
            print(line)
        return 0

    elif sub == "add":
        role = args.role
        host = args.host
        port = getattr(args, "port", 8121) or 8121
        model_override = getattr(args, "model", None)

        node_entry = {"host": host, "port": port}
        if model_override:
            node_entry["model"] = model_override

        refusal = _grid_node_limit_refusal(grid_nodes, role, host)
        if refusal:
            print(refusal)
            return 1

        if role == "reasoning":
            grid_nodes["reasoning"] = node_entry
            # Also update the flat config for LLM router
            update = {
                "reasoning_backend": "openai",
                "reasoning_url": f"http://{host}:{port}/v1",
                "reasoning_model": model_override or "deepseek-r1-8b",
                "grid_nodes": grid_nodes,
            }
        else:  # cluster
            cluster_list = list(grid_nodes.get("cluster", []))
            # Re-adding a known host replaces it IN PLACE: moving it to the end
            # would silently re-point routing at whichever node is now first.
            idx = next((i for i, n in enumerate(cluster_list) if n.get("host") == host), None)
            if idx is None:
                cluster_list.append(node_entry)
            else:
                cluster_list[idx] = node_entry
            grid_nodes["cluster"] = cluster_list
            # Routing uses the FIRST cluster node, so the model must be that
            # node's model -- not the one just added (it may run another model).
            first = cluster_list[0]
            update = {
                "cluster_backend": "openai",
                "cluster_url": f"http://{first['host']}:{first.get('port', 8121)}/v1",
                "cluster_model": first.get("model") or "qwen2.5-32b",
                "grid_nodes": grid_nodes,
            }

        save_saved_config(update)
        print(f"  Added {role} node: {host}:{port}")

        # Quick health check
        _grid_test_node(host, port)

        print("\n  Config saved to ~/.aither/config.json")
        print("  Sync to cloud: adk grid sync")
        return 0

    elif sub == "remove":
        host = args.host
        removed = False

        r_node = grid_nodes.get("reasoning")
        if r_node and r_node.get("host") == host:
            del grid_nodes["reasoning"]
            save_saved_config({
                "reasoning_backend": "",
                "reasoning_url": "",
                "reasoning_model": "",
                "grid_nodes": grid_nodes,
            })
            removed = True
            print(f"  Removed reasoning node: {host}")

        c_nodes = grid_nodes.get("cluster", [])
        new_cluster = [n for n in c_nodes if n.get("host") != host]
        if len(new_cluster) < len(c_nodes):
            grid_nodes["cluster"] = new_cluster
            update = {"grid_nodes": grid_nodes}
            if new_cluster:
                first = new_cluster[0]
                update["cluster_url"] = f"http://{first['host']}:{first.get('port', 8121)}/v1"
                update["cluster_model"] = first.get("model") or "qwen2.5-32b"
            else:
                update["cluster_backend"] = ""
                update["cluster_url"] = ""
                update["cluster_model"] = ""
            save_saved_config(update)
            removed = True
            print(f"  Removed cluster node: {host}")

        if not removed:
            print(f"  No node found with host: {host}")
            return 1
        return 0

    elif sub == "test":
        target = getattr(args, "host", None)
        print()
        print("  Grid Node Tests")
        print("  " + "=" * 50)
        _grid_health_check(saved, grid_nodes, target_host=target)
        print()
        return 0

    elif sub == "sync":
        api_key = saved.get("api_key", "")
        tenant = saved.get("tenant_id", "")
        if not api_key:
            print("  Not logged in. Run: adk login")
            print("  Grid sync requires authentication to store config in your workspace.")
            return 1

        grid_data = {
            "profile": saved.get("profile", ""),
            "backend": saved.get("backend", ""),
            "base_url": saved.get("base_url", ""),
            "model": saved.get("model", ""),
            "reasoning_backend": saved.get("reasoning_backend", ""),
            "reasoning_url": saved.get("reasoning_url", ""),
            "reasoning_model": saved.get("reasoning_model", ""),
            "cluster_backend": saved.get("cluster_backend", ""),
            "cluster_url": saved.get("cluster_url", ""),
            "cluster_model": saved.get("cluster_model", ""),
            "grid_nodes": grid_nodes,
        }

        async def _sync():
            from adk.strata import get_strata
            strata = get_strata()
            import json as _json
            ok = await strata.write(
                _GRID_CONFIG_STRATA_PATH,
                _json.dumps(grid_data, indent=2),
            )
            if ok:
                print(f"  Grid config synced to workspace (tenant: {tenant or 'default'})")
                print("  Pull on another machine: adk grid pull")
            else:
                # Fallback: try direct gateway API
                try:
                    import httpx
                    gateway = saved.get("gateway_url", "https://gateway.aitherium.com")
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        resp = await client.put(
                            f"{gateway}/api/v1/config/grid",
                            json=grid_data,
                            headers={"Authorization": f"Bearer {api_key}"},
                        )
                        if resp.status_code in (200, 201):
                            print("  Grid config synced via gateway")
                            return
                except Exception:
                    pass
                print("  Sync failed — Strata not available and gateway unreachable.")
                print("  Config is saved locally at ~/.aither/config.json")

        asyncio.run(_sync())
        return 0

    elif sub == "pull":
        api_key = saved.get("api_key", "")
        if not api_key:
            print("  Not logged in. Run: adk login")
            return 1

        async def _pull():
            import json as _json
            from adk.strata import get_strata
            strata = get_strata()
            data = await strata.read_text(_GRID_CONFIG_STRATA_PATH)
            if data:
                grid_data = _json.loads(data)
                save_saved_config(grid_data)
                print("  Grid config pulled from workspace and saved locally.")
                print("  Run: adk grid status")
                return

            # Fallback: try gateway API
            try:
                import httpx
                gateway = saved.get("gateway_url", "https://gateway.aitherium.com")
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(
                        f"{gateway}/api/v1/config/grid",
                        headers={"Authorization": f"Bearer {api_key}"},
                    )
                    if resp.status_code == 200:
                        grid_data = resp.json()
                        save_saved_config(grid_data)
                        print("  Grid config pulled from gateway and saved locally.")
                        print("  Run: adk grid status")
                        return
            except Exception:
                pass
            print("  No grid config found in workspace. Run: adk grid sync (from configured machine)")

        asyncio.run(_pull())
        return 0

    elif sub == "enroll":
        ttl = max(60, min(int(getattr(args, "ttl", 1.0) * 3600), 86400))
        body = {"ttl_seconds": ttl, "label": getattr(args, "label", ""), "tenant": getattr(args, "tenant", "")}
        # Self-service first (owner ruling 2026-08-31): the device-flow bearer
        # from `adk login` mints for the caller's OWN tenant, subscription-
        # gated server-side. The admin key remains the fallback for platform
        # operators minting on behalf of a tenant.
        _cfg = load_saved_config()
        _bearer = (_cfg.get("access_token") or _cfg.get("api_key")
                   or os.environ.get("AITHER_API_KEY", "")).strip()
        ok, data = _grid_mesh_request("POST", "/nodes/enroll-token", body=body,
                                      need_key=not bool(_bearer), bearer=_bearer or None)
        if not ok:
            print(f"  {data}")
            return 1
        tok = data.get("enroll_token", "")
        # The server's own `install` string wins. The FALLBACK used to name a
        # retired cluster host whose installer returns 503 "Origin
        # unavailable" — its origin (aitheros-gateway:8777) was never migrated to
        # podman, so the tunnel resolves and then finds nothing behind it. This
        # line ships to PyPI, so the fallback was handing strangers a command
        # that cannot work. Point it at the maintained bootstrap instead — the
        # same command `POST /nodes/enroll-command` emits.
        base = (getattr(args, "url", "") or "https://api.aitherium.com").rstrip("/")
        install = data.get("install") or (
            f'curl -fsSL {base}/bootstrap/join.sh | '
            f'AITHER_NODE_NAME=$(hostname) AITHER_ENROLL_TOKEN={tok} '
            f'AITHER_ENROLL_URL={base} bash'
        )
        tslug = getattr(args, "tenant", "")
        print()
        print(f"  Enrollment token minted (expires in {ttl // 60} min, single-use)"
              + (f", tenant={tslug}" if tslug else ""))
        print("\n  Run this on the target node:")
        print(f"    {install}")
        print("\n  It registers through the tunnel, installs a reboot-safe service, and starts heartbeating.")
        print()
        return 0

    elif sub == "ls":
        ok, data = _grid_mesh_request("GET", "/nodes")
        if not ok:
            print(f"  {data}")
            return 1
        nodes = data.get("nodes", [])
        if not nodes:
            print("  No mesh nodes registered.")
            return 0
        print()
        print("  Mesh Nodes")
        print("  " + "=" * 55)
        for n in nodes:
            hw = n.get("hardware") or {}
            dot = "online " if n.get("status") == "online" else "offline"
            gpu = hw.get("gpu") or "—"
            mem = hw.get("memory_gb")
            mem_s = f"{round(mem)}GB" if isinstance(mem, (int, float)) else "—"
            ctr = len(n.get("services") or n.get("containers") or [])
            tenant = n.get("tenant") or (n.get("labels") or {}).get("tenant") or ""
            name = n.get("name") or n.get("node_id") or "?"
            line = f"  [{dot}] {name:18s} {str(gpu):14s} {mem_s:>6s}  {ctr} ctr"
            if tenant:
                line += f"  tenant={tenant}"
            print(line)
        print()
        return 0

    elif sub == "activate":
        return _grid_activate(getattr(args, "license_key", "") or "")

    elif sub == "deregister":
        node_id = args.node_id
        ok, data = _grid_mesh_request("DELETE", f"/nodes/{node_id}", need_key=True)
        if not ok:
            print(f"  {data}")
            return 1
        print(f"  Removed {data.get('name') or node_id} ({data.get('remaining', '?')} remaining)")
        return 0

    else:
        print()
        print("  adk grid — Manage distributed inference nodes")
        print()
        print("  Commands:")
        print("    adk grid status              Show topology + health")
        print("    adk grid add reasoning <ip>  Add Mac/reasoning node")
        print("    adk grid add cluster <ip>    Add CPU cluster node")
        print("    adk grid remove <ip>         Remove a node")
        print("    adk grid test                Test all nodes")
        print("    adk grid test <ip>           Test specific node")
        print("    adk grid sync                Push config to your Aitherium workspace")
        print("    adk grid pull                Pull config from workspace (new machine)")
        print("    adk grid activate <key>      Activate a Grid Pro/Enterprise license key")
        print()
        print("  Mesh registry (enrolled nodes via the gateway tunnel):")
        print("    adk grid ls                  List enrolled mesh nodes")
        print("    adk grid enroll [--tenant]   Mint a token to onboard a remote node")
        print("    adk grid deregister <id>     Remove a node from the registry")
        print()
        print("  Setup:")
        print("    adk deploy grid              Deploy vLLM + configure grid")
        print("    adk login                    Auth for cloud sync")
        print()
        return 0


def _grid_activate(license_key: str) -> int:
    """`adk grid activate <license-key>` -- install a purchased Grid license.

    The key is the portal's base64 ``{payload, signature}`` envelope (the same
    shape AitherIdentity returns at login). It is VERIFIED before anything is
    written: an unsigned, tampered or expired key is refused (fail-closed). A good
    key is kept under ``~/.aither/licenses/`` beside -- never over -- the account
    license, and its packs are unioned with it. ``-`` reads the
    key from stdin so it need not sit in shell history.
    """
    import base64 as _b64
    import json as _json

    from adk import licensing as _lic

    key = (license_key or "").strip()
    if key == "-":
        key = sys.stdin.read().strip()
    if not key:
        print("  Usage: adk grid activate <license-key>   (or '-' to read it from stdin)")
        return 1
    try:
        envelope = _json.loads(_b64.b64decode(key, validate=True).decode("utf-8"))
    except Exception:  # noqa: BLE001 -- any decode failure is the same refusal
        print("  Refused: not a license key (expected the base64 envelope from your purchase).")
        return 1
    if not (isinstance(envelope, dict) and "payload" in envelope and "signature" in envelope):
        print("  Refused: license key is missing its payload/signature.")
        return 1
    try:
        verified = _lic._license_from_envelope(envelope, source="grid-activate")
    except Exception:  # noqa: BLE001
        verified = None
    if verified is None:
        print("  Refused: license signature did not verify (or the license expired).")
        print("  Nothing was written; your current license is unchanged.")
        return 1

    try:
        _verified, saved_to = _lic.install_offline_license(envelope)
    except (ValueError, OSError) as exc:
        print(f"  Error: could not save the license ({exc})")
        return 1
    _lic.reset_license_manager()
    plan = _lic.get_license_manager().grid_plan()
    limit = "unlimited" if plan.max_nodes < 0 else str(plan.max_nodes)
    print(f"  License activated (tier '{verified.tier.value}') -> {saved_to}")
    print(f"  Grid plan: {plan.name} ({limit} nodes)")
    if plan.sku == _lic.GRID_STARTER_SKU:
        print("  Note: this license carries no Grid Pro/Enterprise SKU; the grid stays on Starter.")
    return 0


def cmd_license(args) -> int:
    """`adk license status|sync|install` -- the license follows your Aitherium account.

    `sync` refreshes ~/.aither/license.json from your account (the packs you bought
    there); it also runs on `adk login`. `install` keeps an OFFLINE key (pasted
    from an email, '-' reads stdin) under ~/.aither/licenses/. Packs from every
    verified license are unioned.
    """
    import json as _json

    from adk import account_license as _acct
    from adk import licensing as _lic

    sub = getattr(args, "license_command", None) or "status"
    as_json = bool(getattr(args, "json", False))
    if sub == "sync":
        res = _acct.sync_account_license(getattr(args, "portal_url", "") or "")
        if as_json:
            print(_json.dumps(res, indent=2))
        elif res["ok"]:
            packs = ", ".join(res["packs"]) or "no packs"
            print(f"  License synced from your account -> tier '{res['tier']}' ({packs})")
        else:
            print(f"  License not synced: {res['error']}")
        return 0 if res["ok"] else 1
    if sub == "install":
        raw = (getattr(args, "license_key", "") or "").strip()
        if raw == "-":
            raw = sys.stdin.read()
        try:
            lic, path = _lic.install_offline_license(_lic.parse_license_text(raw))
        except ValueError as exc:
            print(f"  Refused: {exc}. Nothing was written.")
            return 1
        print(f"  Offline license installed (tier '{lic.tier.value}', packs: "
              f"{', '.join(lic.packs) or 'none'}) -> {path}")
        return 0
    info = _acct.account_summary()
    if as_json:
        print(_json.dumps(info, indent=2))
        return 0
    who = (info["username"] or "signed in") if info["signed_in"] else "not signed in"
    print(f"  Account:  {who}")
    print(f"  Tier:     {info['tier']}")
    print(f"  Packs:    {', '.join(info['packs']) or '(none)'}")
    age = info["synced_seconds_ago"]
    print(f"  Synced:   {'never' if age is None else f'{age // 60} min ago'}")
    if not info["signed_in"]:
        print("  Sign in with `adk login` -- your purchases then sync automatically.")
    return 0


def _grid_mesh_request(method: str, path: str, body: dict | None = None, need_key: bool = False,
                       bearer: str | None = None):
    """Call the gateway node registry through the public Cloudflare tunnel.

    GET /nodes is open; minting/removing are gated by admin credentials (need_key=True,
    sourced from AITHER_INTERNAL_SECRET/AITHER_MASTER_KEY env vars). Since 2026-08-31 the
    enroll-token mint also accepts an authenticated identity (the device-flow bearer from
    `adk login`) for the caller's OWN tenant — pass it via `bearer`. Returns (ok, data|msg).
    Uses a browser UA — Cloudflare 403s the default python-urllib agent.
    """
    import json as _json
    import os as _os
    import ssl as _ssl
    import urllib.request as _ur

    gateway = ""
    if bearer:
        # The self-service (bearer) lane rides the PUBLIC portal proxy: the
        # gateway itself has NO public ingress (tunnel-ingress.yaml: aitheros-
        # gateway:8777 appears only in comments), and cluster.aitherium.com
        # serves PORTAL HTML for every path (measured 2026-08-31) — which is
        # how a "working" mint used to hand a web page back to the adk. The
        # portal route /api/nodes/enroll-token forwards the caller to the
        # gateway in-network; the mint is the security boundary.
        gateway = (_os.environ.get("AITHER_NODE_GATEWAY_URL")
                   or "https://api.aitherium.com/api").rstrip("/")
    else:
        # Admin-key lanes stay OFF the public surface — the X-API-Key IS the
        # internal secret, so only an operator-set in-network URL may carry
        # it. There is deliberately NO public default here: cluster.
        # aitherium.com serves PORTAL HTML for every path (measured
        # 2026-08-31), so a "working" default was a web page. Refuse with the
        # remedy instead of dialing a host that cannot answer.
        gateway = (_os.environ.get("AITHER_NODE_GATEWAY_URL")
                   or _os.environ.get("AITHER_PUBLIC_CLUSTER_URL") or "").rstrip("/")
        if not gateway:
            return False, ("No gateway URL for the node registry. Set "
                           "AITHER_NODE_GATEWAY_URL (operator, in-network) — "
                           "or use the device-flow bearer via `adk login` "
                           "where supported. cluster.aitherium.com serves a "
                           "web page, not the API.")
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; AitherADK/1.0)",
        "Content-Type": "application/json",
    }
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    elif need_key:
        key = (_os.environ.get("AITHER_INTERNAL_SECRET") or _os.environ.get("AITHER_MASTER_KEY") or "").strip()
        if not key:
            return False, "Admin credential required: set AITHER_INTERNAL_SECRET or AITHER_MASTER_KEY to mint or remove nodes."
        headers["X-API-Key"] = key
    data = _json.dumps(body).encode() if body is not None else None
    req = _ur.Request(f"{gateway}{path}", data=data, method=method, headers=headers)
    ctx = _ssl.create_default_context()
    if gateway.startswith("https://aitheros-") or "localhost" in gateway or "127.0.0.1" in gateway:
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
    try:
        with _ur.urlopen(req, context=ctx, timeout=15) as resp:
            return True, _json.loads(resp.read().decode() or "{}")
    except _ur.HTTPError as e:  # noqa: PERF203
        if e.code == 404:
            return False, f"Not found: {path.rsplit('/', 1)[-1]}"
        return False, f"Gateway returned {e.code}"
    except Exception as e:  # noqa: BLE001
        return False, f"Gateway unreachable: {str(e)[:120]}"


def _print_grid_probe(host: str, port: int, result: dict) -> bool:
    state = result.get("state")
    if state == "healthy":
        models = result.get("models") or []
        print(f"  [+] {host}:{port} — healthy, models: {', '.join(models[:3]) or 'default'}")
        return True
    if state == "no_api":
        print(f"  [!] {host}:{port} — healthy but no /v1 API (missing --api-oai?)")
        return False
    print(f"  [x] {host}:{port} — unreachable")
    return False


def _grid_test_node(host: str, port: int) -> bool:
    """Test connectivity and API compatibility of a single grid node."""
    from adk.grid_status import probe_node

    return _print_grid_probe(host, port, probe_node(host, port))


def _grid_health_check(saved: dict, grid_nodes: dict, target_host: str | None = None) -> dict:
    """Run health checks on all or a specific grid node; print and return the status.

    The same ``collect_grid_status`` backs ``GET /grid/status`` on the node server.
    """
    from adk.grid_status import collect_grid_status

    status = collect_grid_status(saved, grid_nodes, target_host=target_host)
    for node in status["nodes"]:
        _print_grid_probe(node["host"], node["port"], node)
    if not status["nodes"] and target_host:
        print(f"  No node found with host: {target_host}")
    return status


# ── Phase 3.6: adk explore — marketplace browser ─────────────────────────


def cmd_explore(args) -> int:
    """Browse packs, agents, and skills in the Aitherium marketplace."""
    genesis_url = _get_genesis_url()
    category = getattr(args, "category", "all").lower()
    free_only = getattr(args, "free", False)

    catalog = _load_pack_catalog(genesis_url)

    if not catalog:
        print("\n  No catalog available. Install awdk or connect to Genesis.\n")
        return 1

    # Filter
    filtered = catalog
    if category == "agents":
        filtered = [p for p in catalog if p.get("type") == "agent_pack"]
    elif category == "tools":
        filtered = [p for p in catalog if p.get("type") == "tool_pack"]
    elif category == "skills":
        filtered = [p for p in catalog if p.get("type") == "skill_pack"]
    elif category == "grid":
        filtered = [p for p in catalog if "grid" in p.get("tags", []) or "distributed" in p.get("tags", [])]

    if free_only:
        filtered = [p for p in filtered if p.get("tier") == "free"]

    # Check installed
    packs_dir = Path.home() / ".aitheros" / "packs"
    installed_ids = set()
    if packs_dir.is_dir():
        for child in packs_dir.iterdir():
            if child.is_dir() and (child / ".toolpack.yaml").exists():
                installed_ids.add(child.name)

    # Group by type
    groups: dict[str, list] = {}
    for p in filtered:
        ptype = p.get("type", "other").replace("_pack", "").replace("_", " ").title()
        groups.setdefault(ptype, []).append(p)

    print()
    print("  Aitherium Marketplace")
    print("  " + "=" * 60)

    for gname in sorted(groups):
        packs = groups[gname]
        print(f"\n  {gname} Packs ({len(packs)})")
        print("  " + "-" * 55)
        for p in packs:
            pid = p.get("id", "?")
            name = p.get("name", pid)
            desc = p.get("description", "")[:70]
            tier = p.get("tier", "free")
            installed = pid in installed_ids
            pricing = p.get("pricing", {})

            icon = "[+]" if installed else "[ ]"
            tier_label = tier
            price = ""
            if pricing.get("subscription_cents"):
                price = f"${int(pricing['subscription_cents']) / 100:.0f}/mo"
            elif pricing.get("one_time_cents"):
                price = f"${int(pricing['one_time_cents']) / 100:.0f}"

            status = "installed" if installed else tier_label
            print(f"  {icon} {name}")
            if desc:
                print(f"      {desc}")
            parts = [status]
            if price:
                parts.append(price)
            if p.get("install_command"):
                parts.append(p["install_command"])
            print(f"      {' | '.join(parts)}")

    total = len(filtered)
    free_count = sum(1 for p in filtered if p.get("tier") == "free")
    inst_count = sum(1 for p in filtered if p.get("id") in installed_ids)

    print(f"\n  {total} packs shown ({free_count} free, {inst_count} installed)")
    print()
    print("  Quick actions:")
    print("    adk explore agents          Browse agent packs")
    print("    adk explore tools --free    Free tool packs only")
    print("    adk explore grid            Grid infrastructure")
    print("    adk pack install <id>       Install a pack")
    print("    adk upgrade <id>            Open checkout page")
    print()
    print("  Full catalog: https://api.aitherium.com/marketplace")
    print()
    return 0


# ── Phase 3.7: adk upgrade — checkout shortcut ──────────────────────────


_UPGRADE_URLS: dict[str, tuple[str, str]] = {
    # The ONLY marketplace detail route that exists is
    # /marketplace/app/[app_id] (src/app/marketplace/app/[app_id]).
    # The bare /marketplace/grid and /marketplace/agent.* shapes 307 to the
    # login gate and then 404 — measured 2026-08-31, gate RSU001. The id
    # slug is catalog data; if a slug ever stops resolving, the detail page
    # renders its own not-found state instead of a route-level 404.
    # Grid SKUs are the ONE `grid:` product in the billing book. The old
    # grid_managed_monthly / grid_setup_onetime SKUs lived in a duplicate `grid:`
    # key that YAML discarded, so those links never reached a buyable SKU.
    "grid-pro": ("https://api.aitherium.com/marketplace/app/grid?sku=grid_pro_monthly",
        "Grid Pro ($19/mo)"),
    "grid-enterprise": (
        "https://api.aitherium.com/marketplace/app/grid?sku=grid_enterprise_monthly",
        "Grid Enterprise ($49/mo)"),
    "managed": (
        "https://api.aitherium.com/marketplace/app/grid?sku=grid_enterprise_monthly",
        "Grid Enterprise ($49/mo)"),
    "grid": ("https://api.aitherium.com/marketplace/app/grid", "Grid Distributed Inference"),
    "demiurge": (
        "https://api.aitherium.com/marketplace/app/agent.demiurge", "Demiurge — Code Architect"),
    "hydra": ("https://api.aitherium.com/marketplace/app/agent.hydra", "Hydra — Code Guardian"),
    "athena": (
        "https://api.aitherium.com/marketplace/app/agent.athena", "Athena — Security Oracle"),
    "lyra": ("https://api.aitherium.com/marketplace/app/agent.lyra", "Lyra — Research Muse"),
    "pro": ("https://api.aitherium.com/pricing", "Professional Plan"),
}


def cmd_upgrade(args) -> int:
    """Open upgrade/checkout page for a pack or plan."""
    target = getattr(args, "target", "").lower().strip()

    if not target:
        print("\n  Upgrade Options\n")
        for key, (url, label) in _UPGRADE_URLS.items():
            print(f"    {key:15s} {label}")
        print()
        print("  Usage: adk upgrade managed")
        print("         adk upgrade demiurge")
        print("         adk upgrade pro")
        print()
        return 0

    if target in _UPGRADE_URLS:
        url, label = _UPGRADE_URLS[target]
    else:
        url = f"https://api.aitherium.com/marketplace/{target}"
        label = target

    print(f"\n  Opening: {label}")
    print(f"  {url}\n")
    if target.startswith("grid") or target == "managed":
        # The purchase reaches this machine as a licence SKU on the next login;
        # login then prints the deploy steps (_grid_post_purchase_steps).
        print("  After checkout:")
        print("    adk login          # pulls the licence that carries your Grid plan")
        print("    adk deploy grid    # sets up the GPU orchestrator and routing\n")

    import webbrowser
    try:
        webbrowser.open(url)
    except Exception:
        print("  (Could not open browser — copy the URL above)")

    return 0


# ── Version check (runs once per day, non-blocking) ─────────────────────


def _version_is_newer(latest: str, current: str) -> bool:
    """True only when `latest` is strictly newer than `current`.

    Uses packaging.version when available (correct pre-release/post-release
    ordering) and falls back to a numeric-tuple compare so this never becomes a
    hard dependency — a version check must never break the CLI it decorates.
    Unparseable input returns False: stay quiet rather than nag wrongly.
    """
    if not latest or not current:
        return False
    try:
        from packaging.version import InvalidVersion, Version
        try:
            return Version(latest) > Version(current)
        except InvalidVersion:
            return False
    except ImportError:
        pass

    def _parts(v: str) -> tuple:
        out = []
        for chunk in v.split("."):
            digits = "".join(ch for ch in chunk if ch.isdigit())
            if not digits:
                break
            out.append(int(digits))
        return tuple(out)

    lp, cp = _parts(latest), _parts(current)
    return bool(lp and cp and lp > cp)


def _check_for_updates() -> None:
    """Check PyPI for newer awdk version. Runs at most once per day.

    Never on an offline box (AITHER_OFFLINE=1|true|yes|on) or with
    ADK_NO_UPDATE_CHECK=1: measured 2026-09-28 in the awsh offline proof, this
    was the only off-box attempt `adk harness serve` made (a DNS lookup of
    pypi.org under --network=none).
    """
    truthy = ("1", "true", "yes", "on")
    if (os.environ.get("AITHER_OFFLINE") or "").strip().lower() in truthy or \
            (os.environ.get("ADK_NO_UPDATE_CHECK") or "").strip().lower() in truthy:
        return
    marker = Path.home() / ".aither" / ".last_update_check"
    now = time.time()

    # Check at most once per day
    if marker.exists():
        try:
            last = float(marker.read_text(encoding="utf-8").strip())
            if now - last < 86400:
                return
        except (ValueError, OSError):
            pass

    try:
        from urllib.request import urlopen
        resp = urlopen("https://pypi.org/pypi/awdk/json", timeout=3)
        data = json.loads(resp.read())
        latest = data.get("info", {}).get("version", "")

        # Read current version
        try:
            from importlib.metadata import version as pkg_version
            current = pkg_version("awdk")
        except Exception:
            current = ""

        # Only nag when the published version is genuinely NEWER. This used to be a
        # bare `latest != current`, which fires in BOTH directions: a user running a
        # newer build than PyPI (a dev install, or the minutes-long window right after
        # a release while the index propagates) was told
        #   "Update available: awdk 2.36.0 -> 2.35.0"
        # i.e. instructed to DOWNGRADE — and this prints on `adk join`, the first
        # command a new contributor ever runs. Seen live on the DGX 2026-07-24.
        if latest and current and _version_is_newer(latest, current):
            print(f"\n  Update available: awdk {current} -> {latest}")
            print("  Run: pip install --upgrade awdk\n")

        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(now), encoding="utf-8")
    except Exception:
        pass  # Best effort, never crash


# ── Phase 4: aither costs — token economy visibility ──────────────────────

def cmd_costs(args):
    """Show cloud inference costs and savings."""
    sub = getattr(args, "costs_command", None)

    # Try Genesis API first
    def _genesis_get(path: str) -> dict | None:
        import urllib.request
        import urllib.error
        try:
            url = os.environ.get("AITHER_URL", "http://localhost:8001")
            req = urllib.request.Request(f"{url.rstrip('/')}{path}")
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read())
        except Exception:
            return None

    if sub == "budget":
        amount = getattr(args, "amount", 0)
        if amount <= 0:
            print("Usage: adk costs budget <amount_usd>")
            return 1
        result = _genesis_get(f"/costs/budget?monthly_usd={amount}")
        if result:
            print(f"  Monthly budget set to ${amount:.2f}")
        else:
            # Save locally
            budget_path = Path.home() / ".aither" / "cost_budget.json"
            budget_path.parent.mkdir(parents=True, exist_ok=True)
            budget_path.write_text(json.dumps({"monthly_budget_usd": amount}))
            print(f"  Monthly budget set to ${amount:.2f} (local — Genesis not running)")
        return 0

    elif sub == "compare":
        period = getattr(args, "period", "week")
        result = _genesis_get(f"/costs/compare?period={period}")
        if result:
            print(f"\n  Cost Comparison ({result.get('period', period)})")
            print("  " + "=" * 45)
            print(f"  Actual spend:          ${result.get('actual_cost_usd', 0):.4f}")
            print(f"  Est. raw API cost:     ${result.get('estimated_raw_api_cost_usd', 0):.4f}")
            print(f"  Savings:               ${result.get('savings_usd', 0):.4f} ({result.get('savings_percent', 0):.1f}%)")
            print(f"  Local requests:        {result.get('local_requests', 0)}")
            print(f"  Cloud requests:        {result.get('cloud_requests', 0)}")
        else:
            # Read local cost log
            _show_local_costs("compare", getattr(args, "period", "week"))
        return 0

    else:
        # Default: summary
        period = getattr(args, "period", "day")
        result = _genesis_get(f"/costs/summary?period={period}")
        if result:
            print(f"\n  Cost Summary ({result.get('period', period)})")
            print("  " + "=" * 45)
            print(f"  Total spend:     ${result.get('total_cost_usd', 0):.4f}")
            print(f"  Requests:        {result.get('total_requests', 0)} ({result.get('cloud_requests', 0)} cloud, {result.get('local_requests', 0)} local)")
            print(f"  Tokens:          {result.get('total_tokens', 0):,}")

            by_provider = result.get("by_provider", {})
            if by_provider:
                print("\n  By Provider:")
                for prov, cost in by_provider.items():
                    print(f"    {prov:15s} ${cost:.4f}")

            budget = result.get("monthly_budget_usd", 0)
            remaining = result.get("budget_remaining_usd")
            if budget:
                print(f"\n  Budget: ${budget:.2f}/mo  Remaining: ${remaining:.2f}")
        else:
            _show_local_costs("summary", period)
        return 0


def _show_local_costs(mode: str, period: str):
    """Fallback: read local cost JSONL when Genesis is not running."""
    from datetime import datetime, timedelta, timezone

    days_map = {"day": 1, "week": 7, "month": 30}
    days = days_map.get(period, 1)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    # Search for cost log
    candidates = [
        Path.home() / ".aither" / "cloud_costs.jsonl",
        Path.cwd() / "data" / "cloud_costs.jsonl",
        Path.cwd() / "AitherOS" / "data" / "cloud_costs.jsonl",
    ]
    log_path = None
    for c in candidates:
        if c.exists():
            log_path = c
            break

    if not log_path:
        print("\n  No cost data found (Genesis not running, no local cost log)")
        print("  Costs are tracked when cloud providers are used via AitherOS")
        return

    total = 0.0
    count = 0
    local_count = 0
    try:
        with open(log_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    ts = entry.get("timestamp", "")
                    if ts:
                        entry_time = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        if entry_time < cutoff:
                            continue
                    cost = entry.get("cost_usd", 0) or 0
                    total += cost
                    if entry.get("provider") == "local":
                        local_count += 1
                    else:
                        count += 1
                except (json.JSONDecodeError, ValueError):
                    continue
    except OSError:
        pass

    print(f"\n  Cost Summary — {period} (local log)")
    print("  " + "=" * 40)
    print(f"  Total spend:  ${total:.4f}")
    print(f"  Cloud reqs:   {count}")
    print(f"  Local reqs:   {local_count}")


def _mcp_tool_row(tool) -> tuple:
    """(name, description, tier) for one MCP tool.

    ``MCPBridge.list_tools()`` returns ``MCPTool`` dataclasses; older callers and
    raw manifests hand over dicts. Reading only ``.get`` printed
    "MCP: not available ('MCPTool' object has no attribute 'get')" for every
    signed-in user (measured 2026-11-12).
    """
    if isinstance(tool, dict):
        get = tool.get
    else:
        def get(key, default=""):
            return getattr(tool, key, default)
    return (str(get("name", "") or "?"), str(get("description", "") or ""),
            str(get("tier", "") or ""))


def cmd_tools(args):
    """Dispatch tools subcommands (list, sync)."""
    # Dispatch to sync subcommand if specified
    if getattr(args, "tools_command", None) == "sync":
        return cmd_tools_sync(args)

    # Default to list behavior (including when tools_command is 'list' or None)
    import asyncio

    async def _tools():
        from adk.builtin_tools import get_builtin_registry

        # Local built-in tools + enabled local tool packs (~/.aitheros/packs)
        reg = get_builtin_registry()
        pack_counts: dict[str, int] = {}
        try:
            from adk.pack_mcp import load_enabled_pack_tools
            pack_counts = load_enabled_pack_tools(reg)
        except Exception as exc:
            print(f"Warning: could not load local tool packs: {exc}", file=sys.stderr)
        local_tools = reg.list_tools()

        print("Local Tools")
        print("=" * 50)
        for t in sorted(local_tools, key=lambda x: x.name):
            desc = (t.description or "")[:60]
            print(f"  {t.name:30s} {desc}")
        loaded_packs = sorted(k for k, v in pack_counts.items() if v > 0)
        pack_total = sum(v for v in pack_counts.values() if v > 0)
        pack_note = (
            f" (includes {pack_total} from enabled packs: {', '.join(loaded_packs)})"
            if pack_total > 0
            else ""
        )
        print(f"\n  Total: {len(local_tools)} local tools{pack_note}")

        # MCP tools (if connected)
        api_key = os.environ.get("AITHER_API_KEY", "")
        if not api_key:
            saved = load_saved_config()
            api_key = saved.get("api_key", "")

        if api_key:
            try:
                from adk.mcp import MCPBridge
                bridge = MCPBridge(api_key=api_key)
                mcp_tools = await bridge.list_tools()
                print("\nMCP Tools (cloud)")
                print("=" * 50)
                rows = sorted((_mcp_tool_row(t) for t in mcp_tools), key=lambda r: r[0])
                for name, desc, tier in rows[:20]:
                    marker = f" [{tier}]" if tier else ""
                    print(f"  {name:30s} {desc[:50]}{marker}")
                print(f"\n  Total: {len(mcp_tools)} MCP tools")
                if getattr(args, "upgrade", False):
                    print("\n  Upgrade at: https://api.aitherium.com/pricing")
            except Exception as e:
                print(f"\n  MCP: not available ({e})")
        else:
            print("\n  MCP: no API key (run 'adk login' for cloud tools)")

    asyncio.run(_tools())
    return 0


def cmd_tools_sync(args):
    """Sync entitled tools from platform to local cache (~/.aither/tools-manifest.json)."""
    import asyncio
    import stat

    async def _sync_tools():
        import httpx
        from adk.auth import resolve_credentials
        from adk.config import Config

        # Resolve credentials and gateway URL
        try:
            creds = resolve_credentials()
        except Exception as e:
            print(f"Error: Failed to resolve credentials: {e}")
            return 1

        if not creds.access_token:
            print("Error: No API key found. Run 'adk login' first.")
            return 1

        config = Config.from_env()
        gateway_url = config.gateway_url.rstrip("/")
        url = f"{gateway_url}/tools/manifest"

        # Prepare authorization header
        auth_header = f"Bearer {creds.access_token}"

        # Check for cached manifest and build If-None-Match header
        cache_path = Path.home() / ".aither" / "tools-manifest.json"
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        headers = {"Authorization": auth_header}
        if cache_path.exists():
            try:
                cached_data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cached_data, dict) and "version" in cached_data:
                    headers["If-None-Match"] = cached_data["version"]
                    if getattr(args, "verbose", False):
                        print(f"Using cached version: {cached_data['version']}")
            except (json.JSONDecodeError, OSError):
                pass

        # Fetch tools manifest. The active profile's token can be a kind this route
        # refuses while the `adk login` session on the same machine is accepted
        # (measured 2026-11-12: 401 for the profile key, 200 for the session), so a
        # 401 is retried with each other stored credential before giving up.
        tokens = [creds.access_token]
        try:
            from adk.mcp_setup import auth_candidates, may_try_every_credential
            if may_try_every_credential(url):
                tokens += [tok for tok, _ in auth_candidates() if tok not in tokens]
        except Exception:  # noqa: BLE001 - the first credential still gets its try
            pass
        try:
            async with httpx.AsyncClient(timeout=30, verify=tls_verify()) as client:
                for token in tokens:
                    headers["Authorization"] = f"Bearer {token}"
                    response = await client.get(url, headers=headers)
                    if response.status_code != 401:
                        break
        except Exception as e:
            print(f"Error: Failed to fetch tools manifest: {e}")
            return 1

        # Handle response status codes
        if response.status_code == 304:
            # Not Modified — cache is current
            print("Tools manifest is up to date (cached).")
            return 0
        elif response.status_code == 401:
            print(f"Error: Authentication failed. {gateway_url} refused every stored "
                  "credential. Check your API key (adk login).")
            return 1
        elif response.status_code == 503:
            print("Error: Platform unavailable. Please try again later.")
            return 1
        elif response.status_code == 200:
            # Success — parse and cache the manifest
            try:
                manifest = response.json()
            except Exception as e:
                print(f"Error: Failed to parse tools manifest: {e}")
                return 1

            # Validate response structure
            if not isinstance(manifest, dict):
                print("Error: Unexpected response format from server.")
                return 1

            tools_list = manifest.get("tools", [])
            if not isinstance(tools_list, list):
                print("Error: Invalid tools list in response.")
                return 1

            # Write to cache with restricted permissions (0600)
            try:
                cache_path.write_text(
                    json.dumps(manifest, indent=2),
                    encoding="utf-8"
                )
                cache_path.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0600
                tool_count = len(tools_list)
                print(f"Synced {tool_count} tools to ~/.aither/tools-manifest.json")
                if getattr(args, "verbose", False):
                    print(f"Manifest version: {manifest.get('version', 'unknown')}")
                return 0
            except Exception as e:
                print(f"Error: Failed to write tools manifest to cache: {e}")
                return 1
        else:
            print(
                f"Error: Server returned {response.status_code}: "
                f"{response.text[:200]}"
            )
            return 1

    return asyncio.run(_sync_tools())


def cmd_backup(args):
    """Backup all ~/.aither/ data."""
    import tarfile
    import time as _time

    data_dir = Path.home() / ".aither"
    if not data_dir.exists():
        print("Nothing to backup — ~/.aither/ does not exist")
        return 1

    ts = _time.strftime("%Y%m%d-%H%M%S")
    output = getattr(args, "output", None) or f"aither-backup-{ts}.tar.gz"
    output_path = Path(output)

    # Count files
    files = list(data_dir.rglob("*"))
    file_count = sum(1 for f in files if f.is_file())

    print(f"Backing up {file_count} files from ~/.aither/")

    with tarfile.open(str(output_path), "w:gz") as tar:
        tar.add(str(data_dir), arcname=".aither")

    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"Saved: {output_path} ({size_mb:.1f}MB)")
    return 0


def cmd_ingest(args):
    """Ingest files into the agent's knowledge graph with optional brain sync."""
    import asyncio

    target = Path(args.path or ".")
    agent_name = getattr(args, "agent", "default")
    brain_sync = getattr(args, "brain", False)
    brain_url = getattr(args, "brain_url", "")
    classification = getattr(args, "classification", "internal")
    chunk_size = getattr(args, "chunk_size", 2000)
    chunk_overlap = getattr(args, "chunk_overlap", 200)
    workspace_id = getattr(args, "workspace", "default")
    skip_embeddings = getattr(args, "skip_embeddings", False)
    dry_run = getattr(args, "dry_run", False)

    async def _ingest():
        from adk.ingest import ingest_files

        if not target.exists():
            print(f"Error: path not found: {target}")
            return 1

        print(f"Ingesting files from {target}...")
        if brain_sync:
            print(f"  Brain sync: ENABLED (workspace: {workspace_id})")
        else:
            print("  Brain sync: disabled (local only)")
        print(f"  Classification: {classification}")
        print(f"  Chunk size: {chunk_size} bytes, overlap: {chunk_overlap} bytes")

        result = await ingest_files(
            path=target,
            classification=classification,
            brain_sync=brain_sync,
            brain_url=brain_url,
            workspace_id=workspace_id,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            skip_embeddings=skip_embeddings,
            dry_run=dry_run,
            agent_name=agent_name,
        )

        # Print summary
        print()
        print("=" * 60)
        print("Ingest Summary")
        print("=" * 60)
        print(f"Total files scanned:      {result.files_total}")
        print(f"Files ingested:           {result.files_ingested}")
        print(f"Files skipped:            {result.files_skipped}")
        if result.skipped_files:
            for path, reason in result.skipped_files[:5]:
                print(f"  - {path}: {reason}")
            if len(result.skipped_files) > 5:
                print(f"  ... and {len(result.skipped_files) - 5} more")
        print()
        print(f"Chunks created:           {result.chunks_created}")
        print(f"Chunks embedded:          {result.chunks_embedded}")
        if result.embedding_degraded:
            print("  WARNING: Embedding degraded (fallback dimension)")
        print()
        if brain_sync:
            print(f"Brain sync status:        {'SUCCESS' if result.brain_synced else 'FAILED'}")
            print(f"Chunks synced to hub:     {result.chunks_synced}")
        else:
            print("Brain sync:               disabled")
        print()
        if result.errors:
            print("Errors encountered:")
            for error in result.errors:
                print(f"  ! {error}")
        print("=" * 60)

        # Return appropriate exit code
        if result.errors and result.files_ingested == 0:
            return 1
        return 0

    return asyncio.run(_ingest())


def cmd_sync(args):
    """AitherDrive — bidirectional file sync with AitherOS platform."""
    import asyncio

    action = getattr(args, "sync_action", None)
    if action == "packs":
        # Workspace pack convergence: its own plane, not the AitherDrive file sync.
        from adk.sync.packs import main as _sync_packs_main
        return _sync_packs_main(args)
    if not action:
        # Default: show status
        action = "status"

    def _load_config():
        """Load auth config from ~/.aither/config.json."""
        cfg_path = Path.home() / ".aither" / "config.json"
        if not cfg_path.exists():
            print("Not logged in. Run `adk login` first.")
            sys.exit(1)
        import json
        return json.loads(cfg_path.read_text(encoding="utf-8"))

    async def _run():
        from adk.sync import SyncManager, SyncManifest, MANIFEST_FILE
        from adk.client.services.strata import StrataClient
        from adk.client.services.data_plane import DataPlaneClient

        if action == "init":
            cfg = _load_config()
            tenant_id = cfg.get("tenant_id", "")
            if not tenant_id:
                print("No tenant_id in config. Run `adk login` first.")
                return 1

            sync_dir = Path(getattr(args, "directory", ".")).resolve()
            if not sync_dir.is_dir():
                print(f"Directory not found: {sync_dir}")
                return 1

            # Check if already initialized
            if (sync_dir / MANIFEST_FILE).exists():
                print(f"Already initialized: {sync_dir / MANIFEST_FILE}")
                return 0

            import httpx
            token = cfg.get("access_token", cfg.get("api_key", ""))
            headers = {}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if tenant_id:
                headers["X-Tenant-ID"] = tenant_id
            async with httpx.AsyncClient(timeout=30.0, headers=headers) as http:
                async def get_client():
                    return http

                strata_url = cfg.get("strata_url", os.environ.get(
                    "AITHER_STRATA_URL", "http://localhost:8136"))
                dp_url = cfg.get("data_plane_url", os.environ.get(
                    "AITHER_DATAPLANE_URL", "http://localhost:8170"))
                strata = StrataClient(strata_url, get_client)
                data_plane = DataPlaneClient(dp_url, get_client)
                mgr = SyncManager(sync_dir, strata, data_plane, tenant_id)
                result = await mgr.init()

            if result.get("status") == "initialized":
                print(f"Sync root initialized at {sync_dir}")
                print(f"  Node ID:    {result['node_id']}")
                print(f"  Source ID:  {result.get('source_id', 'n/a')}")
                print(f"  Files:      {result['files_scanned']}")
                print()
                print("Run `adk sync push` to upload or `adk sync watch` to auto-sync.")
            else:
                print(f"Already initialized (node: {result.get('node_id', '?')})")
            return 0

        # All other actions require an existing manifest
        sync_dir = Path(".").resolve()
        manifest_path = sync_dir / MANIFEST_FILE
        if not manifest_path.exists():
            # Walk up to find manifest
            for parent in sync_dir.parents:
                if (parent / MANIFEST_FILE).exists():
                    sync_dir = parent
                    manifest_path = parent / MANIFEST_FILE
                    break
            else:
                print("Not a sync root. Run `adk sync init` first.")
                return 1

        manifest = SyncManifest(sync_dir)
        manifest.load()

        cfg = _load_config()
        token = cfg.get("access_token", cfg.get("api_key", ""))
        tenant_id = manifest.tenant_id or cfg.get("tenant_id", "")

        import httpx
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if tenant_id:
            headers["X-Tenant-ID"] = tenant_id

        async with httpx.AsyncClient(timeout=60.0, headers=headers) as http:
            async def get_client():
                return http

            strata_url = cfg.get("strata_url", os.environ.get(
                "AITHER_STRATA_URL", "http://localhost:8136"))
            dp_url = cfg.get("data_plane_url", os.environ.get(
                "AITHER_DATAPLANE_URL", "http://localhost:8170"))
            strata = StrataClient(strata_url, get_client)
            data_plane = DataPlaneClient(dp_url, get_client)
            mgr = SyncManager(sync_dir, strata, data_plane, tenant_id, manifest.node_id)
            mgr.manifest = manifest

            if action == "status":
                st = mgr.status()
                print(f"Sync root: {sync_dir}")
                print(f"Node:      {manifest.node_id}")
                print(f"Last sync: {manifest.last_sync_at or 'never'}")
                print(f"Status:    {st.summary()}")
                if st.new:
                    for f in st.new[:10]:
                        print(f"  + {f}")
                    if len(st.new) > 10:
                        print(f"  ... and {len(st.new) - 10} more")
                if st.changed:
                    for f in st.changed[:10]:
                        print(f"  ~ {f}")
                    if len(st.changed) > 10:
                        print(f"  ... and {len(st.changed) - 10} more")
                if st.deleted:
                    for f in st.deleted[:10]:
                        print(f"  - {f}")
                    if len(st.deleted) > 10:
                        print(f"  ... and {len(st.deleted) - 10} more")

            elif action == "push":
                print("Pushing local changes...")
                result = await mgr.push()
                print(f"Uploaded: {result['uploaded']}  Deleted: {result['deleted']}")
                if result["errors"]:
                    for e in result["errors"][:5]:
                        print(f"  Error: {e}")

            elif action == "pull":
                print("Pulling remote changes...")
                result = await mgr.pull()
                print(f"Downloaded: {result['downloaded']}")
                if result.get("errors"):
                    for e in result["errors"][:5]:
                        print(f"  Error: {e}")

            elif action == "watch":
                started = await mgr.watch()
                if not started:
                    print("watchdog not installed. Install with:")
                    print("  pip install awdk[sync]")
                    return 1
                print(f"Watching {sync_dir} for changes (Ctrl+C to stop)...")
                try:
                    while True:
                        await asyncio.sleep(1)
                except KeyboardInterrupt:
                    mgr.stop()
                    print("\nWatcher stopped.")

            elif action == "stop":
                mgr.stop()
                print("Watcher stopped.")

            elif action == "ignore":
                pattern = getattr(args, "pattern", "")
                if pattern:
                    mgr.add_ignore(pattern)
                    print(f"Added ignore pattern: {pattern}")

            elif action == "config":
                print(f"Sync root:     {sync_dir}")
                print(f"Node ID:       {manifest.node_id}")
                print(f"Tenant ID:     {manifest.tenant_id}")
                print(f"Source ID:     {manifest.source_id}")
                print(f"Strata prefix: {manifest.strata_prefix}")
                print(f"Conflict:      {manifest.conflict_strategy}")
                print(f"Settings sync: {manifest.settings_sync}")
                print(f"Max file size: {manifest.max_file_size // (1024*1024)}MB")
                print(f"Ignore:        {', '.join(manifest.ignore)}")
                print(f"Tracked files: {len(manifest.files)}")

        return 0

    return asyncio.run(_run())


def _quickstart_enroll(args) -> int:
    """``adk quickstart`` with no flag: sign in → enrol this device → show it.

    Three verbs a stranger would otherwise have to discover separately, run in
    the order the fleet needs them. Each step is the REAL command's function, so
    the flags and failure modes are the ones `adk login` / `adk enroll` /
    `adk devices status` document. A failing step ends the run with its exit
    code — nothing here is best-effort, because a "quickstart" that prints
    success over a device nobody can see is the phone.sh failure again.
    """
    from adk.devices import cmd_devices
    from adk.fleet_enroll import _load_auth_config

    # Step 1: identity. Skip the browser when a login is already on disk.
    print("  Step 1: Sign in")
    print("  " + "-" * 38)
    auth = _load_auth_config()
    who = (auth.get("user") or {}).get("username") or auth.get("tenant_slug") or ""
    if auth.get("access_token") and not getattr(args, "api_key", None):
        print(f"  Already signed in{' as ' + who if who else ''}.")
    else:
        class LoginArgs:
            email = None
            password = None
            api_key = getattr(args, "api_key", None) or None
            portal_url = ""
            no_sync = False
        rc = cmd_login(LoginArgs())
        if rc != 0:
            print("  Sign-in failed — stopping. Fix that, then re-run `adk quickstart`.")
            return rc

    # Step 2: enrol with the probed (or named) inference server.
    print()
    print("  Step 2: Enrol this device")
    print("  " + "-" * 38)

    class EnrollArgs:
        portal = None
        genesis = None
        no_heartbeat = False
        force = False
        inference_url = getattr(args, "inference_url", None) or "auto"
        node_class = default_node_class(getattr(args, "node_class", None))
    rc = cmd_enroll(EnrollArgs())
    if rc != 0:
        return rc

    # Step 3: read it back from the registry, not from what we just printed.
    print("  Step 3: Your device, as the fleet sees it")
    print("  " + "-" * 38)

    class StatusArgs:
        devices_command = "status"
        node_id = None
        json = False
    rc = cmd_devices(StatusArgs())
    if rc != 0:
        return rc

    print()
    print("  Next steps:")
    print("    adk devices list     Every device in your workspace")
    print("    adk start            Start chatting with your codebase")
    print("    adk setup            Local GPU / inference wizard")
    print("    adk quickstart --cloud   Bring your own provider keys instead")
    print()
    return 0


def cmd_quickstart(args):
    """Quickstart: sign in + enrol + show (default), or BYOK provider keys (--cloud)."""

    cloud_mode = getattr(args, "cloud", False)

    print()
    print("  AitherADK Quickstart")
    print("  ====================")
    print()

    if not cloud_mode:
        return _quickstart_enroll(args)

    # --cloud: bring-your-own provider keys. No device flow, no enrollment —
    # this configures WHICH cloud models adk calls, not a device in your fleet.
    saved = load_saved_config()
    if saved.get("setup_backend") == "cloud":
        print("  Already configured: cloud backend")
        print("  Run 'adk doctor' to check health, 'adk backend set <provider>' to switch, or 'adk start' to begin.")
        print()
        return 0

    # Check for brain_pack.yaml in marketplace/local projects
    brain_pack_path = None
    if Path("brain_pack.yaml").exists():
        brain_pack_path = Path("brain_pack.yaml")
    elif Path("config/brain_pack.yaml").exists():
        brain_pack_path = Path("config/brain_pack.yaml")

    if brain_pack_path:
        print(f"  Found brain pack: {brain_pack_path}")
        try:
            import yaml
            with open(brain_pack_path) as f:
                brain = yaml.safe_load(f) or {}
            agent_name = brain.get("agent_name", "agent")
            model = brain.get("model", "")
            llm_backend = brain.get("llm_backend", "auto")
            print(f"    Agent: {agent_name}")
            print(f"    Model: {model or 'auto'}")
            print(f"    Backend: {llm_backend}")
            print()

            if model and llm_backend == "local":
                print(f"  Preparing model: {model}")
        except Exception as e:
            print(f"  Warning: could not parse brain pack: {e}")
            brain_pack_path = None
            print()

    if cloud_mode:
        # ── Cloud-only quickstart ──────────────────────────────────────
        print("  Cloud-Only Setup (no GPU required)")
        print("  " + "-" * 38)
        print()

        # Step 1: API key setup
        print("  Step 1: Connect Cloud Providers")
        print("  " + "-" * 38)
        print("  Enter API keys for at least one cloud provider.")
        print("  Press Enter to skip.")
        print("  (Using Google AI Plan / Ultra OAuth? Run: adk auth google-ai-plan --set-default)\n")

        keys = _load_provider_keys()
        configured_providers = []

        for pname in ("openai", "anthropic", "gemini", "deepseek", "openrouter"):
            info = _KNOWN_PROVIDERS[pname]
            existing = keys.get(pname, "") or os.environ.get(info["env"], "")
            if existing:
                print(f"  {info['label']}: already configured ({_mask_key(existing)})")
                configured_providers.append(pname)
                continue
            try:
                val = input(f"  {info['label']} API key: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if val:
                keys[pname] = val
                os.environ[info["env"]] = val
                ok, msg = _test_provider_key(pname, val)
                icon = "+" if ok else "x"
                print(f"    [{icon}] {msg}")
                if ok:
                    configured_providers.append(pname)
                _push_key_to_vault(pname, val)

        _save_provider_keys(keys)

        if not configured_providers:
            print("\n  No providers configured. At least one API key (or OAuth login) is required for cloud mode.")
            print("  API keys:   adk keys set <openai|anthropic|gemini|deepseek|openrouter> <key>")
            print("  Google OAuth: adk auth google-ai-plan --set-default")
            print("  Free gateway: adk backend set gateway")
            return 1

        # Step 2: Auto-select routing preset
        print()
        print("  Step 2: Routing Configuration")
        print("  " + "-" * 38)

        if set(configured_providers) >= {"openai", "anthropic", "deepseek"}:
            preset = "quality"
        elif "anthropic" in configured_providers and "deepseek" in configured_providers:
            preset = "balanced"
        elif "deepseek" in configured_providers:
            preset = "budget"
        else:
            preset = "balanced"

        print(f"  Auto-selected preset: {preset}")
        print("  (Change later with: adk routing preset <budget|balanced|quality>)")

        # Apply preset
        class RoutingArgs:
            routing_command = "preset"
            preset_name = preset
        cmd_routing(RoutingArgs())

        # Set cloud mode in ADK config and clear any stale local endpoint/model
        save_saved_config(
            {
                "setup_backend": "cloud",
                "cloud_mode": "cloud_first",
                "configured_providers": configured_providers,
            },
            unset=("default_backend", "inference_url", "default_model", "inference_model"),
        )

        # Step 2.5: Test cloud memory
        print()
        print("  Step 2.5: Cloud Memory")
        print("  " + "-" * 38)
        gateway_url = "https://gateway.aitherium.com"
        try:
            import httpx as _httpx
            _mem_resp = _httpx.post(
                f"{gateway_url}/v1/memory/teach",
                json={"content": "adk_quickstart_test", "category": "system"},
                timeout=5.0,
            )
            if _mem_resp.status_code in (200, 201):
                print("  Cloud memory: connected")
                save_saved_config({
                    "spirit_url": gateway_url,
                    "spirit_teach_path": "/v1/memory/teach",
                    "spirit_recall_path": "/v1/memory/recall",
                })
            else:
                print("  Cloud memory: not available (memories will be local-only)")
        except Exception:
            print("  Cloud memory: not available (memories will be local-only)")

        # Step 3: Cost estimate
        print()
        print("  Step 3: Ready!")
        print("  " + "-" * 38)
        print()
        print(f"  Configured providers: {', '.join(configured_providers)}")
        print(f"  Routing preset: {preset}")
        print()
        print("  Estimated costs per 1,000 requests:")
        print("    Budget preset:    ~$0.50 - $2.00")
        print("    Balanced preset:  ~$2.00 - $8.00")
        print("    Quality preset:   ~$5.00 - $20.00")
        print()
        print("  Set a budget:  adk costs budget 50")
        print("  View costs:    adk costs")
        print()
        print("  Next steps:")
        print("    adk backend test     Verify cloud inference works")
        print("    adk start            Start chatting with your codebase")
        print("    adk shell            Interactive terminal with agents")
        print("    adk explore          Browse 47 packs (agents, tools, skills)")
        print("    adk deploy grid      Distributed inference (GPU + Mac + cluster)")
        print("    adk doctor           Check system health")
        print()

        if brain_pack_path:
            print("  Marketplace pack shortcuts:")
            print("    adk run              Launch your packaged agent")
            print("    docker compose up -d")
            print()
            print("  To deploy an agent:")
            print("    adk deploy agent")
            print()
            print("  To add cloud MCP tools:")
            print("    adk mcp add mcp.aitherium.com --api-key <your-key>")
            print()

        # Offer local orchestrator
        try:
            answer = input("  Set up a local orchestrator to reduce costs further? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer in ("y", "yes"):
            from adk.setup_cli import cmd_setup
            class SetupArgs:
                shortcut = None
                tier = None
                mode = "hybrid"
                reasoning_api = None
                reasoning_model = ""
                dgx_spark = None
                stack = None
                dry_run = False
                non_interactive = False
                hf_token = ""
                api_key = getattr(args, "api_key", "") or ""
                output = "docker-compose.vllm.yml"
                force = False
            cmd_setup(SetupArgs())

        return 0


def cmd_quickstart_local(args):
    """
    One-command local inference quickstart.

    Detects hardware → picks backend (llamacpp/vllm/bonsai) →
    installs & verifies → launches agent.
    """
    from adk import llamacpp_setup
    from adk.local_backends import pick_backend, docker_available

    print()
    print("  AitherADK Local Inference Quickstart")
    print("  ====================================")
    print()

    # Step 1: Detect accelerator
    print("  [1/5] Detecting hardware...")
    accel = llamacpp_setup.detect_accel()
    print(
        f"  Hardware: {accel.os_family}/{accel.arch}, "
        f"accel={accel.kind}, GPU={accel.name}, "
        f"VRAM={accel.vram_gb:.1f}GB, RAM={accel.ram_gb:.1f}GB"
    )

    # Step 2: Pick backend
    print()
    print("  [2/5] Selecting backend...")
    backend = pick_backend(
        accel,
        prefer=getattr(args, "backend", "auto"),
        docker_available_override=docker_available(),
    )
    # Bonsai without Docker (2026-10-14, a customer's Windows PC): the weights and the
    # llama-server that install-bonsai.ps1 installed are on disk, so start THAT server
    # natively; only with neither a native server nor Docker fall to plain llama.cpp.
    # This used to go straight to the Docker-only `adk bonsai-local` and fail.
    from adk import local_model_server as _lms
    native_server = _lms.find_local_model_server() if backend == "bonsai" else None
    if backend == "bonsai" and native_server is None and not docker_available():
        print("  (Bonsai needs its installed server or Docker; neither is here -> llama.cpp)")
        backend = "llamacpp"
    print(f"  Backend: {backend}")
    if backend == "aithercore":
        print("    (AitherCore on awzeal-core: zero-PyTorch GHCR container, auto-picks 3B/8B/14B-Mixed)")
    elif backend == "vllm":
        print("    (NVIDIA CUDA + Docker: optimal throughput)")
    elif backend == "bonsai":
        print("    (Bonsai: 1-bit, runs anywhere)")
    else:
        print("    (llama.cpp: pure stdlib, no dependencies)")

    # Step 3: Install backend
    print()
    print("  [3/5] Installing inference backend...")

    if backend == "aithercore":
        from adk.aithercore_local import start_aithercore_local

        ac_port = getattr(args, "port", 8000) or 8000
        ac_res = start_aithercore_local(
            model=getattr(args, "model", None) or "auto",
            port=ac_port,
            dry_run=getattr(args, "dry_run", False),
        )
        if not ac_res.get("ok"):
            print(f"  ERROR: {ac_res.get('error')}", file=sys.stderr)
            return 1
        endpoint = ac_res["endpoint"]
        model_name = (ac_res.get("tier") or {}).get("alias") or ac_res.get("model") or "aithercore-8b-mixed"
        if getattr(args, "dry_run", False):
            print(f"  [DRY] Would pull {ac_res['image']} and run: {' '.join(ac_res['run_cmd'])}")

    elif backend == "llamacpp":
        result = llamacpp_setup.install(
            quant=None,  # auto-detect from hardware
            port=getattr(args, "port", llamacpp_setup.DEFAULT_PORT),
            service=True,
            dry_run=getattr(args, "dry_run", False),
        )
        if not result.success:
            print(
                f"  ERROR: {result.error}",
                file=sys.stderr,
            )
            return 1
        endpoint = f"http://localhost:{result.port}/v1"
        model_name = result.quant

    elif backend == "vllm":
        # Use setup_cli's cmd_setup for Docker-based vLLM
        from adk.setup_cli import cmd_setup

        class SetupArgs:
            shortcut = None
            tier = None
            mode = "auto"
            reasoning_api = None
            reasoning_model = ""
            dgx_spark = None
            stack = None
            dry_run = getattr(args, "dry_run", False)
            non_interactive = True
            hf_token = ""
            api_key = getattr(args, "api_key", "") or ""
            output = "docker-compose.vllm.yml"

        setup_result = cmd_setup(SetupArgs())
        if setup_result != 0:
            print("  ERROR: vLLM setup failed", file=sys.stderr)
            return 1
        endpoint = "http://localhost:8209/v1"
        model_name = "auto"
    elif backend == "bonsai" and native_server is not None:
        if getattr(args, "dry_run", False):
            print(f"  [DRY] Would start the installed model server: {native_server['argv'][0]}")
        else:
            print(f"  Starting the installed model server ({native_server['weights']}) ...")
            started = _lms.start_local_model_server(native_server)
            if not started.get("ok"):
                print(f"  ERROR: {started.get('error')}", file=sys.stderr)
                return 1
        endpoint = native_server["inference_url"]
        model_name = native_server["model"]
    elif backend == "bonsai":
        # pick_backend returns "bonsai" on a CPU-only box with Docker; this
        # branch did not exist, so quickstart-local printed "unknown backend
        # bonsai" for the very backend it had just chosen (2026-09-12).
        class _BArgs:
            port = getattr(args, "port", None) or BONSAI_LOCAL_PORT
            dry_run = getattr(args, "dry_run", False)
            stop = False
            container = True  # this branch is the Docker one; see pick_backend
        rc = cmd_bonsai_local(_BArgs())
        if rc != 0:
            print("  ERROR: adk bonsai-local failed (see above). Without the Docker image, "
                  "run:  curl -fsSL https://aitherium.com/install-bonsai.sh | sh -s -- --with-adk",
                  file=sys.stderr)
            return 1
        endpoint = f"http://127.0.0.1:{_BArgs.port}/v1"
        model_name = "bonsai-27b"
    else:
        print(f"  ERROR: unknown backend {backend}", file=sys.stderr)
        return 1

    # Step 4: Verify with smoke test. A failed verification FAILS the command —
    # proving inference actually works is the entire point of "quickstart".
    print()
    print("  [4/5] Verifying endpoint...")
    if getattr(args, "dry_run", False):
        print("  [DRY] Skipping smoke test")
    else:
        if backend == "aithercore":
            ok = True  # already verified via /health + /v1/chat/completions in start_aithercore_local
        elif backend in ("llamacpp", "vllm"):
            import time

            verify_port = getattr(args, "port", 8209) if backend == "llamacpp" else 8209
            # Wait for the freshly-started service to bind + load the model.
            for _ in range(60):
                if llamacpp_setup.status(port=verify_port).running:
                    break
                time.sleep(2)
            ok = llamacpp_setup.smoke_test(port=verify_port)
        else:  # bonsai
            ok = llamacpp_setup.smoke_test(port=int(endpoint.rsplit(":", 1)[1].split("/")[0]))
        if not ok:
            print(
                "  ERROR: Smoke test failed — the endpoint did not return a valid "
                "completion. The backend may have failed to start or load the model. "
                "Check logs and re-run.",
                file=sys.stderr,
            )
            return 1
    print(f"  Endpoint ready: {endpoint}")

    # Step 5: Persist config
    print()
    print("  [5/5] Saving configuration...")
    _persist = {
        "setup_backend": backend,
        "inference_url": endpoint,
        "inference_model": model_name,
    }
    if backend == "bonsai":
        # Make it the explicit backend too, so the router's explicit branch
        # (not just the desktop/inference_url sniff) selects it.
        _persist["default_backend"] = "bonsai-local"
        _persist["default_model"] = model_name
    if getattr(args, "dry_run", False):
        print("  [DRY] Skipping config save (~/.aither/config.json untouched)")
    else:
        save_saved_config(_persist)
        print("  Config saved to ~/.aither/config.json")

    # Banner
    print()
    print("=" * 60)
    print("  Local Inference Backend Ready!")
    print("=" * 60)
    print()
    print(f"  Endpoint:  {endpoint}")
    print(f"  Model:     {model_name}")
    print(f"  Backend:   {backend}")
    print()
    print("  Next steps:")
    print("    adk start              Chat with your codebase")
    print("    adk shell              Interactive terminal")
    print("    adk doctor             Check system health")
    print()

    return 0


def cmd_status(args):
    """Show the running agent (adk up) plus backend and service status."""
    import asyncio

    from adk import agent_daemon as daemon

    # ── Local agent (from `adk up`) ──
    st = daemon.read_status()
    agent_state = None
    if st:
        alive = daemon.pid_alive(st.get("server_pid"))
        # not_before: a foreign daemon answering our port is not our health.
        healthy = daemon.wait_for_health(
            st.get("port", 8080), timeout=3,
            not_before=st.get("spawned_at")) if alive else False
        agent_state = {
            **st,
            "running": alive,
            "health": "healthy" if healthy else ("stale" if not alive else "unhealthy"),
            "tunnel_running": daemon.pid_alive(st.get("tunnel_pid")),
        }
        # What the OS has, not what adk-up.json remembers. A run made with
        # --no-persist never had an entry: that is "no", not "missing".
        _wanted = bool(st.get("autostart")) or st.get("autostart_state") == "missing"
        _verified = daemon.autostart_state()
        if _wanted or _verified.get("state") == "present":
            _report_autostart(agent_state, _verified)

    if getattr(args, "json", False):
        print(json.dumps(agent_state or {"running": False}, indent=2))
        return 0

    if agent_state:
        print("AitherADK Agent")
        print("=" * 50)
        icon = "+" if agent_state["running"] else "-"
        print(f"  [{icon}] {agent_state.get('identity', 'aither'):12s} "
              f":{agent_state.get('port')} ({agent_state['health']})")
        if agent_state.get("invoke_url"):
            print(f"      tunnel: {agent_state['invoke_url']} "
                  f"({'up' if agent_state['tunnel_running'] else 'down'})")
        _auto = agent_state.get("autostart") or (
            "MISSING" if agent_state.get("autostart_state") in ("missing", "other-home")
            else "no")
        print(f"      registered: {agent_state.get('registered')}   "
              f"autostart: {_auto}")
        if _auto == "MISSING":
            print(_autostart_line({"state": agent_state.get("autostart_state"),
                                   "owner": agent_state.get("autostart_owner")}))
        print()

    async def _status():
        import httpx
        from adk.config import load_saved_config

        checks = {
            "Genesis": os.environ.get("AITHER_URL", "http://localhost:8001"),
            "vLLM": os.environ.get("AITHER_VLLM_URL", os.environ.get("VLLM_URL", "http://localhost:8209")),
            "awnode": "http://localhost:8090",
            "Gateway": os.environ.get("AITHER_GATEWAY_URL", "https://gateway.aitherium.com"),
        }

        # Add Qdrant if configured
        qdrant_url = os.environ.get("AITHER_FLEET_QDRANT_URL", "")
        if not qdrant_url:
            try:
                saved = load_saved_config()
                qdrant_url = saved.get("qdrant_url", "")
            except Exception:
                pass
        if qdrant_url:
            checks["Qdrant"] = qdrant_url

        print("AitherADK Backend Status")
        print("=" * 50)

        # The backend the user CONFIGURED (adk backend set / install-bonsai.sh
        # --with-adk) comes first. Until 2026-09-12 this command never read it,
        # so a working Bonsai on :8080 printed nothing but DOWN rows and
        # "No API key", and users concluded the install had failed.
        try:
            _cfg = load_saved_config()
        except Exception:
            _cfg = {}
        cfg_backend = (_cfg.get("default_backend") or "").strip()
        cfg_url = (_cfg.get("inference_url") or "").strip()
        if cfg_backend and cfg_url:
            cfg_status = "DOWN"
            try:
                async with httpx.AsyncClient(timeout=3.0) as c:
                    _base = cfg_url.rstrip("/")
                    r = await c.get(f"{_base}/models" if _base.endswith("/v1") else f"{_base}/v1/models")
                    cfg_status = "UP" if r.status_code == 200 else f"HTTP {r.status_code}"
            except Exception:
                pass
            _model = _cfg.get("default_model") or ""
            print(f"  [{'+' if cfg_status == 'UP' else '-'}] {'Configured':12s} "
                  f"{(cfg_backend + ' ' + cfg_url):45s} {cfg_status}"
                  + (f"  ({_model})" if _model else ""))

        # Self-hosted servers the user started (install-bonsai.sh :8080,
        # `adk bonsai-local` :8090, ...): the same ladder LLMRouter uses.
        try:
            from adk.local_inference import discover_local_endpoint
            found = await discover_local_endpoint()
            if found.found and found.source in ("env", "port"):
                print(f"  [+] {'Local':12s} {found.endpoint_url:45s} UP"
                      + (f"  ({found.model})" if found.model else ""))
        except Exception:
            pass

        for name, url in checks.items():
            try:
                async with httpx.AsyncClient(timeout=3.0) as c:
                    hp = "/health"
                    if name == "Qdrant":
                        hp = "/healthz"
                    r = await c.get(f"{url.rstrip('/')}{hp}")
                    status = "UP" if r.status_code == 200 else f"HTTP {r.status_code}"
            except Exception:
                status = "DOWN"
            icon = "+" if status == "UP" else "-"
            print(f"  [{icon}] {name:12s} {url:45s} {status}")

        # Scan additional vLLM ports, plus the active space's embed lane: in the
        # aither-code-embed space that is :8229 (`adk models use aither-code-embed`),
        # which a :8209-only scan never saw.
        try:
            from adk.embeddings import embed_lane_port

            _embed_port = embed_lane_port()
        except Exception:  # noqa: BLE001 -- an unknown space keeps the nomic scan
            _embed_port = 8209
        _scan = [(p, "vLLM") for p in (8201, 8202, 8203, 8209)]
        if _embed_port not in (8201, 8202, 8203, 8209):
            _scan.append((_embed_port, "Embeddings"))
        for extra_port, _label in _scan:
            try:
                async with httpx.AsyncClient(timeout=2.0) as c:
                    r = await c.get(f"http://localhost:{extra_port}/health")
                    if r.status_code == 200:
                        url = f"http://localhost:{extra_port}"
                        print(f"  [+] {_label:12s} {url:45s} UP")
            except Exception:
                pass

        # API key check
        saved = {}
        try:
            saved = load_saved_config()
        except Exception:
            pass

        api_key = os.environ.get("AITHER_API_KEY", "")
        if api_key:
            print(f"\n  Portal API Key: {_key_hint(api_key)}")
        elif saved.get("api_key"):
            print(f"\n  Portal API Key (saved): {_key_hint(saved['api_key'])}")
        else:
            print("\n  Portal: No API key. Run: adk connect --api-key <key>")

        # Qdrant API key check
        qdrant_key = os.environ.get("AITHER_FLEET_QDRANT_API_KEY", "")
        if qdrant_key:
            print(f"  Qdrant API Key: {_key_hint(qdrant_key)}")
        elif saved.get("qdrant_api_key"):
            print(f"  Qdrant API Key (saved): {_key_hint(saved['qdrant_api_key'])}")
        else:
            if qdrant_url:
                print("  Qdrant: No API key configured. Run: adk stack qdrant")

    asyncio.run(_status())
    return 0


def cmd_start(args):
    """Zero-config agent start — index, connect, chat. Works for anyone."""
    import asyncio
    import time as _time

    target = os.path.abspath(args.path or ".")
    project_name = os.path.basename(target)

    # ── Banner ──────────────────────────────────────────────────────
    print()
    print("  AitherADK")
    print("  =========")
    print()

    # ── Step 1: Detect project ──────────────────────────────────────
    skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv",
                 ".tox", "dist", "build", ".mypy_cache", "site-packages"}

    def _count_files(root, ext):
        count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            count += sum(1 for f in filenames if f.endswith(ext))
            if count > 5000:
                break  # Good enough
        return count

    py_count = _count_files(target, ".py")
    ts_count = _count_files(target, ".ts")
    js_count = _count_files(target, ".js")

    # Count all file types for a richer picture
    md_count = _count_files(target, ".md")
    txt_count = _count_files(target, ".txt")
    json_count = _count_files(target, ".json")
    yaml_count = _count_files(target, ".yaml") + _count_files(target, ".yml")
    total_files = py_count + ts_count + js_count + md_count + txt_count + json_count + yaml_count

    # Classify workspace type
    lang = None
    if py_count >= ts_count and py_count >= js_count and py_count > 5:
        lang = "Python"
    elif ts_count > 5:
        lang = "TypeScript"
    elif js_count > 5:
        lang = "JavaScript"

    workspace_parts = []
    if lang:
        workspace_parts.append(f"{lang} ({py_count or ts_count or js_count} files)")
    if md_count > 0:
        workspace_parts.append(f"{md_count} docs")
    if json_count + yaml_count > 0:
        workspace_parts.append(f"{json_count + yaml_count} configs")
    if txt_count > 0:
        workspace_parts.append(f"{txt_count} text files")

    if workspace_parts:
        print(f"  Workspace:  {project_name} -- {', '.join(workspace_parts)}")
    else:
        print(f"  Workspace:  {project_name} (empty or no recognized files)")
    print(f"  Directory:  {target}")

    # ── Step 2: Detect LLM backend ──────────────────────────────────
    explicit_model = getattr(args, "model", None)
    explicit_provider = getattr(args, "provider", None)
    if explicit_model or explicit_provider:
        llm_info = _resolve_explicit_backend(explicit_provider, explicit_model)
    else:
        llm_info = _detect_llm_backend()
    print(f"  LLM:        {llm_info['display']}")

    # ── Step 3: Index codebase (if applicable) ────────────────────
    code_graph = None
    memory_graph = None  # pre-existing REPL /stats,/memory refs were undefined (NameError)
    if lang == "Python" and py_count > 0:
        from adk.faculties.code_graph import CodeGraph
        code_graph = CodeGraph()
        print()
        print(f"  Indexing {py_count} Python files...", end="", flush=True)
        t0 = _time.perf_counter()
        stats = asyncio.run(code_graph.index_codebase(target))
        elapsed = _time.perf_counter() - t0
        print(f" {stats['total_chunks']:,} chunks in {elapsed:.1f}s")
    elif total_files > 0:
        print("  Code index: Skipped (no Python files -- code search works with Python)")
    else:
        print("  Code index: Skipped (empty directory)")

    # ── Step 4: Set up memory ───────────────────────────────────────
    # Suppress noisy warnings for casual use
    _logging = __import__("logging")
    _logging.getLogger("adk.graph_memory").setLevel(_logging.ERROR)
    _logging.getLogger("adk.identity").setLevel(_logging.ERROR)

    from adk.graph_memory import GraphMemory
    graph = GraphMemory(agent_name=project_name)
    mem_stats = asyncio.run(graph.get_stats())
    if mem_stats.get("nodes", 0) > 0:
        print(f"  Memory:     {mem_stats['nodes']} memories restored from previous sessions")
    else:
        print("  Memory:     New (will persist across sessions)")

    # ── Step 5: Build agent ─────────────────────────────────────────
    print()

    from adk.agent import AitherAgent
    from adk.llm import LLMRouter

    llm_kwargs = {}
    if llm_info.get("provider"):
        llm_kwargs["provider"] = llm_info["provider"]
    if llm_info.get("base_url"):
        llm_kwargs["base_url"] = llm_info["base_url"]
    if llm_info.get("model"):
        llm_kwargs["model"] = llm_info["model"]
    if llm_info.get("api_key"):
        llm_kwargs["api_key"] = llm_info["api_key"]

    llm = LLMRouter(**llm_kwargs) if llm_kwargs else None

    # Build system prompt based on what's available
    prompt_parts = [
        f"You are a helpful assistant for the '{project_name}' workspace.",
        f"The workspace is at: {target}",
    ]
    if code_graph:
        prompt_parts.append(
            "You have code_search and code_context tools — ALWAYS search before answering code questions."
        )
    prompt_parts.append(
        "You have remember/recall tools for persistent memory across sessions. "
        "Use them proactively to store important findings and user preferences."
    )
    prompt_parts.append(
        "You also have file tools (read_file, write_file, search_files, list_directory) "
        "for working with any files in the workspace."
    )
    prompt_parts.append(
        "Be direct and helpful. If you're unsure, search first, then answer."
    )

    agent = AitherAgent(
        name=project_name,
        llm=llm,
        system_prompt=" ".join(prompt_parts),
    )

    if code_graph:
        agent.set_code_graph(code_graph)
    # GraphMemory is already wired via agent._graph in __init__

    # ── Step 6: Interactive chat loop ───────────────────────────────
    print()
    capabilities = []
    if code_graph:
        capabilities.append("search your code")
    capabilities.append("read/write files")
    capabilities.append("remember things across sessions")
    if not llm_info.get("reachable", True) or not llm_info.get("provider"):
        print("  No LLM backend is answering yet -- pick a way forward:")
        print("    1. Local model (free, no account): adk quickstart-local   (Ollama / llama.cpp on this machine)")
        print("    2. Aitherium gateway:              adk login              (or set AITHER_API_KEY via aitherium.com)")
        print("    3. Bring your own API key:         adk keys set anthropic (or OPENAI_API_KEY / ANTHROPIC_API_KEY + ADK_ALLOW_PAID_CLOUD=1)")
        print()
    else:
        print(f"  Ready! I can {', '.join(capabilities)}.")
        print("  Just ask a question. Type /help for commands, /quit to exit.")
        print()

    session_id = agent.new_session()

    async def _chat_loop():
        while True:
            try:
                user_input = input("  You > ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break

            if not user_input:
                continue

            if user_input.lower() in ("/quit", "/exit", "/q"):
                break

            if user_input.lower() == "/help":
                print()
                print("  /quit     Exit")
                print("  /stats    Show index stats")
                print("  /memory   Show memory stats")
                print("  /forget   Clear session memory")
                print("  /reindex  Re-index the codebase")
                print()
                continue

            if user_input.lower() == "/stats":
                if code_graph:
                    print(f"  Code index: {len(code_graph.chunks):,} chunks, "
                          f"{code_graph.total_files} files, "
                          f"{code_graph.memory_usage_mb:.1f}MB")
                if memory_graph:
                    ms = memory_graph.get_stats()
                    print(f"  Memory:     {ms['nodes']} memories, {ms['edges']} connections")
                print(f"  Workspace:  {target}")
                continue

            if user_input.lower() == "/memory":
                if memory_graph:
                    ms = memory_graph.get_stats()
                    print(f"  Nodes: {ms['nodes']}, Edges: {ms['edges']}, "
                          f"Embeddings: {ms['embeddings_cached']}")
                else:
                    print("  (memory graph not initialized)")
                continue

            if user_input.lower() == "/forget":
                agent.new_session()
                print("  Session cleared.")
                continue

            if user_input.lower() == "/reindex":
                if code_graph:
                    print("  Re-indexing...", end="", flush=True)
                    stats = await code_graph.index_codebase(target)
                    print(f" {stats['total_chunks']:,} chunks")
                continue

            # Chat
            try:
                response = await agent.chat(
                    user_input,
                    session_id=session_id,
                    effort=5,
                )
                print()
                print(f"  {response.content}")
                print()
                if response.tool_calls_made:
                    tools_used = ", ".join(set(
                        t.split("[")[0] for t in response.tool_calls_made
                    ))
                    print(f"  [tools: {tools_used}]")
                    print()
            except Exception as e:
                print(f"\n  Error: {e}\n")

    asyncio.run(_chat_loop())

    # Save memory on exit (suppress noisy HMAC warnings)
    logging = __import__("logging")
    logging.getLogger("adk.faculties").setLevel(logging.ERROR)
    if memory_graph:
        memory_graph.save()
    print("  Memory saved. Goodbye!")
    return 0


def _resolve_explicit_backend(provider: str = None, model: str = None) -> dict:
    """Resolve an explicitly requested provider/model to connection info."""
    provider_keys_path = Path.home() / ".aither" / "provider_keys.json"
    keys = {}
    if provider_keys_path.exists():
        try:
            import json as _j
            keys = _j.loads(provider_keys_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    # Shortcut names
    shortcuts = {
        # 2026-09-10: vendor ids are `deepseek-flash` (V4.1 Flash) + `deepseek-v4-pro`;
        # `deepseek-v4-flash` is a temporary alias and `deepseek-v4-pro` is routed to
        # V4.1 Flash from 2026-09-14 (vendor changelog) — both shortcuts land on it.
        # 2026-11-12 (owner): the DeepSeek API answers 402; DeepSeek-V4 runs LOCALLY on
        # the DGX pool behind the spine. The model shortcuts land there; only
        # `--provider deepseek` reaches the paid API.
        "deepseek-flash": ("aither", "deepseek-v4-flash-pool"),
        "deepseek-pro": ("aither", "deepseek-v4-flash-pool"),
        "deepseek": ("aither", "deepseek-v4-flash-pool"),
        "openrouter": ("openrouter", "deepseek/deepseek-v4-flash"),
        "local": ("local", ""),
        "llamacpp": ("local", ""),
        "aither": ("aither", ""),
        "spine": ("aither", ""),
    }

    if model and model in shortcuts:
        provider, model = shortcuts[model]
    if provider == "spine":
        provider = "aither"
    if not provider:
        # Local first (owner 2026-11-12): a bare --model goes to the AitherOS spine,
        # never to the paid DeepSeek API.
        provider = "aither"

    configs = {
        "aither": {
            # The AitherOS spine (MicroScheduler): https + AitherNet CA, 127.0.0.1.
            # `vllm` is the provider that speaks its TLS; `openai` would refuse the cert.
            "provider": "vllm",
            "base_url": "https://127.0.0.1:8150/v1",
            "api_key": "not-needed",
            "model": model or "aither-orchestrator",
            "display": f"AitherOS spine ({model or 'aither-orchestrator'})",
        },
        "deepseek": {
            "provider": "openai",
            "base_url": "https://api.deepseek.com/v1",
            "api_key": keys.get("deepseek", os.environ.get("DEEPSEEK_API_KEY", "")),
            "model": model or "deepseek-flash",
            "display": f"DeepSeek ({model or 'deepseek-flash'})",
        },
        "openrouter": {
            "provider": "openai",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": keys.get("openrouter", os.environ.get("OPENROUTER_API_KEY", "")),
            "model": model or "deepseek/deepseek-v4-flash",
            "display": f"OpenRouter ({model or 'deepseek/deepseek-v4-flash'})",
        },
        "local": {
            # `adk setup llamacpp` serves an OpenAI-compatible llama-server here.
            "provider": "openai",
            "base_url": "http://localhost:8200/v1",
            "api_key": "not-needed",
            "model": model or "aither-orchestrator",
            "display": f"llama.cpp ({model or 'aither-orchestrator'})",
        },
        "openai": {
            "provider": "openai",
            "api_key": keys.get("openai", os.environ.get("OPENAI_API_KEY", "")),
            "model": model or "gpt-4o-mini",
            "display": f"OpenAI ({model or 'gpt-4o-mini'})",
        },
        "anthropic": {
            "provider": "anthropic",
            "api_key": keys.get("anthropic", os.environ.get("ANTHROPIC_API_KEY", "")),
            "model": model or "claude-sonnet-4-6",
            "display": f"Anthropic ({model or 'claude-sonnet-4-6'})",
        },
    }

    info = configs.get(provider, configs["aither"])
    if not info.get("api_key") and provider not in ("local", "aither"):
        info["display"] += " [NO KEY — run: adk keys set " + provider + "]"
    return info


def _spine_info(label: str, *, reachable: bool = True) -> dict:
    from adk.core.model import SPINE_HOST_URL, spine_url_from_env
    base = (spine_url_from_env() or SPINE_HOST_URL).rstrip("/")
    return {
        "provider": "vllm",
        "base_url": f"{base}/v1",
        "api_key": "not-needed",
        "model": "aither-orchestrator",
        "display": f"{label} -- {base}",
        "reachable": reachable,
    }


def _probe_spine_backend():
    """The spine's connection info when its /health answers 200, else ``None``.

    Probes ``https://`` with AitherNet CA first; on TLS/protocol mismatch against
    a plain-HTTP standby ``:8150``, transparently falls back to ``http://``.
    """
    try:
        import httpx

        from adk._router_probe import alternate_router_scheme_url, should_retry_alternate_scheme
        from adk._tls import tls_verify

        info = _spine_info("AitherOS spine")
        base = info["base_url"][: -len("/v1")]
        try:
            resp = httpx.get(f"{base}/health", timeout=2.0, verify=tls_verify())
            return info if resp.status_code == 200 else None
        except Exception as exc:
            alt = alternate_router_scheme_url(base)
            if alt and should_retry_alternate_scheme(base, exc):
                alt_verify = tls_verify() if alt.startswith("https://") else True
                resp = httpx.get(f"{alt}/health", timeout=2.0, verify=alt_verify)
                if resp.status_code == 200:
                    return {
                        **info,
                        "base_url": f"{alt}/v1",
                        "display": f"AitherOS spine -- {alt}",
                    }
            return None
    except Exception:
        return None


def _detect_llm_backend():
    """Detect available LLM backend. Returns dict with provider info."""
    # 0. What the user configured (adk backend set / install-bonsai.sh --with-adk)
    # wins over anything sniffed: until 2026-09-12 `adk start` ignored saved
    # config and grabbed the cloud key instead of the Bonsai the user
    # had just installed, while printing "LLM: None detected!" for it.
    try:
        from adk.config import load_saved_config
        _cfg = load_saved_config()
        _b = (_cfg.get("default_backend") or "").strip()
        _u = (_cfg.get("inference_url") or "").strip()
        if _b and _u and _b not in ("gateway", "auto"):
            import httpx
            _base = _u.rstrip("/")
            _models_url = f"{_base}/models" if _base.endswith("/v1") else f"{_base}/v1/models"
            resp = httpx.get(_models_url, timeout=2.0)
            if resp.status_code == 200:
                data = resp.json()
                model_id = (_cfg.get("default_model")
                            or (data["data"][0]["id"] if data.get("data") else "")
                            or "default")
                return {
                    "provider": "openai" if _b in ("vllm", "llamacpp", "lmstudio", "bonsai", "bonsai-local") else _b,
                    "base_url": _base if _base.endswith("/v1") else f"{_base}/v1",
                    "model": model_id,
                    "api_key": "not-needed",
                    "display": f"{_b} ({model_id}) — configured",
                }
    except Exception:
        pass

    # 0b. A self-hosted server on a known loopback port (same ladder as
    # LLMRouter and aitherium.com): install-bonsai.sh :8080, bonsai-local :8090 ...
    try:
        import asyncio as _aio
        from adk.local_inference import discover_local_endpoint
        found = _aio.run(discover_local_endpoint())
        if found.found and found.source in ("env", "port") and found.endpoint_url:
            _base = found.endpoint_url.rstrip("/")
            return {
                "provider": "openai",
                "base_url": _base if _base.endswith("/v1") else f"{_base}/v1",
                "model": found.model or "default",
                "api_key": "not-needed",
                "display": f"Local ({found.model or _base})",
            }
    except Exception:
        pass

    # 1. The AitherOS spine (MicroScheduler) on this host: https + AitherNet CA.
    _spine = _probe_spine_backend()
    if _spine:
        return _spine

    # 2. Check for vLLM
    try:
        import httpx
        for port in (8201, 8202, 8203, 8209, 8000):
            try:
                resp = httpx.get(f"http://localhost:{port}/v1/models", timeout=1.0)
                if resp.status_code == 200:
                    data = resp.json()
                    model_id = data["data"][0]["id"] if data.get("data") else "unknown"
                    return {
                        "provider": "openai",
                        "base_url": f"http://localhost:{port}/v1",
                        "model": model_id,
                        "api_key": "not-needed",
                        "display": f"vLLM ({model_id})",
                    }
            except Exception:
                continue
    except ImportError:
        pass

    # 3. Check for Elysium API key
    api_key = os.environ.get("AITHER_API_KEY", "")
    if not api_key:
        config_path = Path.home() / ".aither" / "config.json"
        if config_path.exists():
            try:
                import json as _j
                cfg = _j.loads(config_path.read_text(encoding="utf-8"))
                api_key = cfg.get("api_key", "")
            except Exception:
                pass
    if api_key:
        return {
            "provider": "gateway",
            "base_url": "https://mcp.aitherium.com/v1",
            "api_key": api_key,
            "model": "aither-orchestrator",
            "display": "Elysium Cloud (aither-orchestrator)",
        }

    # 4. Paid provider keys join auto-detect ONLY with ADK_ALLOW_PAID_CLOUD=1, and the
    # DeepSeek API never does (owner 2026-11-12: its account answers 402). Name it
    # with `--provider deepseek` to reach it.
    _paid = (os.environ.get("ADK_ALLOW_PAID_CLOUD") or "").strip().lower()
    if _paid not in ("1", "true", "yes", "on"):
        return _spine_info("AitherOS spine (not answering yet)", reachable=False)
    provider_keys_path = Path.home() / ".aither" / "provider_keys.json"
    if provider_keys_path.exists():
        try:
            import json as _j
            pkeys = _j.loads(provider_keys_path.read_text(encoding="utf-8"))
            if pkeys.get("openrouter"):
                return {
                    "provider": "openai",
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key": pkeys["openrouter"],
                    "model": "deepseek/deepseek-v4-flash",
                    "display": "OpenRouter (DeepSeek V4 Flash)",
                }
        except Exception:
            pass

    # 5. Check for OpenAI key
    openai_key = os.environ.get("OPENAI_API_KEY", "")
    if openai_key:
        return {
            "provider": "openai",
            "api_key": openai_key,
            "model": "gpt-4o-mini",
            "display": "OpenAI (gpt-4o-mini)",
        }

    # 5. Check for Anthropic key
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if anthropic_key:
        return {
            "provider": "anthropic",
            "api_key": anthropic_key,
            "model": "claude-sonnet-4-20250514",
            "display": "Anthropic (claude-sonnet-4-20250514)",
        }

    return {
        "display": "None detected! Run 'adk setup llamacpp' or set AITHER_API_KEY",
    }


def cmd_index(args):
    """Index a codebase for code search via CodeGraph."""
    import asyncio
    import time as _time

    target = os.path.abspath(args.path)
    if not os.path.isdir(target):
        print(f"Error: {target} is not a directory")
        return 1

    print(f"Indexing: {target}")
    print()

    from adk.faculties.code_graph import CodeGraph

    cg = CodeGraph()

    def on_progress(frac, msg):
        bar_len = 30
        filled = int(bar_len * frac)
        bar = "#" * filled + "-" * (bar_len - filled)
        print(f"\r  [{bar}] {frac*100:5.1f}%  {msg:<50}", end="", flush=True)

    t0 = _time.perf_counter()
    stats = asyncio.run(cg.index_codebase(target, on_progress=on_progress))
    elapsed = _time.perf_counter() - t0
    print()  # newline after progress bar
    print()
    print(f"  Files:      {stats['total_files']:,}")
    print(f"  Functions:  {stats['functions']:,}")
    print(f"  Methods:    {stats['methods']:,}")
    print(f"  Classes:    {stats['classes']:,}")
    print(f"  Total:      {stats['total_chunks']:,} chunks in {elapsed:.1f}s")

    if args.embed:
        print()
        print("Generating embeddings...")
        try:
            embed_stats = asyncio.run(cg.embed_chunks(on_progress=on_progress))
            print()
            print(f"  Embedded:   {embed_stats.get('new', 0)} new, {embed_stats.get('cached', 0)} cached")
            print(f"  Backend:    {embed_stats.get('model', 'unknown')}")
        except Exception as e:
            print(f"\n  Embedding failed: {e}")
            print("  (Install sentence-transformers for local embeddings, or set AITHER_API_KEY for cloud)")

    if args.stats:
        print()
        metrics = cg.get_python_metrics()
        print(f"  Total lines:      {metrics['total_py_lines']:,}")
        print(f"  Avg complexity:   {metrics['avg_complexity']}")
        print(f"  Test functions:   {metrics['test_functions']:,}")
        if metrics.get("top_complex_files"):
            print("  Most complex:")
            for name, cx in metrics["top_complex_files"][:5]:
                print(f"    {name}: {cx}")

    # Test a sample query
    print()
    sample_results = asyncio.run(cg.query("main", max_results=3))
    if sample_results:
        print("  Sample query 'main':")
        for r in sample_results:
            print(f"    {r.chunk_type.value}: {r.name} @ {Path(r.source_path).name}:{r.start_line}")

    print()
    print("Done! Use in your agent:")
    print()
    print("    from adk.faculties import CodeGraph")
    print("    cg = CodeGraph()")
    print(f"    await cg.index_codebase(\"{target}\")")
    print("    agent.set_code_graph(cg)")
    return 0


def _connect_elysium(args):
    """Connect to a desktop AitherOS instance via --elysium flag."""
    import asyncio

    async def _run():
        from adk.elysium_connect import connect_to_desktop

        url = args.elysium
        token = getattr(args, "token", None)

        print()
        print("  AitherOS Desktop Connect (Elysium)")
        print("  ===================================")
        print()
        print(f"  Desktop: {url}")

        result = await connect_to_desktop(url, token=token)

        if not result.get("ok"):
            print(f"  [!!] Connection failed: {result.get('error', 'unknown')}")
            return 1

        print("  [OK] Genesis reachable")

        if result.get("token"):
            print(f"  [OK] Node token: {result['token'][:16]}...")

        if result.get("mesh_joined"):
            print(f"  [OK] Mesh joined (node: {result.get('node_id', 'unknown')[:16]})")
        else:
            print("  [--] Mesh join: skipped or failed")

        if result.get("wireguard"):
            print("  [OK] WireGuard tunnel active")
        else:
            print("  [--] WireGuard: not configured (direct LAN is fine)")

        print(f"  [OK] Remote inference: {result.get('core_llm_url', 'N/A')}")
        print(f"  [OK] Config saved to {result.get('config_saved', '~/.aither/config.json')}")

        print()
        print("  Next steps:")
        print("    adk run              # Start agent server")
        print("    adk run --mesh       # Start with mesh hosting (share your tools)")
        print("    adk status           # Check backend status")
        print()

        return 0

    return asyncio.run(_run())


def cmd_admin(args):
    """Administration commands (mesh tokens + Windows ADAC-style platform CLI/scripts)."""

    admin_cmd = getattr(args, "admin_command", None)

    if admin_cmd == "create-token":
        return _admin_create_token(args)
    if admin_cmd in {"recipes", "directory", "appliances", "workflows", "invites"}:
        from adk.adac import dispatch_admin_adac

        return dispatch_admin_adac(args)
    else:
        print(
            "  Usage: adk admin {recipes|directory|appliances|workflows|invites|create-token} ...\n"
            "  Try:   adk admin recipes\n"
            "         adk admin directory stats --dry-run --emit all"
        )
        return 1


def _admin_create_token(args):
    """Create a node token on the desktop for mesh enrollment."""
    import asyncio
    import platform as plat

    async def _run():
        import httpx

        url = args.url.rstrip("/")
        name = args.name or plat.node()

        print()
        print("  AitherOS Admin — Create Node Token")
        print("  ===================================")
        print()
        print(f"  Genesis: {url}")
        print(f"  Node name: {name}")

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{url}/admin/nodes/create",
                    json={
                        "node_name": name,
                        "capabilities": ["mcp", "inference"],
                    },
                )
                if resp.status_code in (200, 201):
                    data = resp.json()
                    token = data.get("token") or data.get("node_token", "")
                    node_id = data.get("node_id", "")

                    print()
                    print("  [OK] Token created!")
                    print(f"  Node ID: {node_id}")
                    print(f"  Token:   {token}")
                    print()
                    print("  Use on the laptop:")
                    print(f"    adk connect --elysium {url} --token {token}")
                    print()
                    print("  Or set environment variables:")
                    print(f"    export AITHER_CORE_URL={url}")
                    print(f"    export AITHER_NODE_TOKEN={token}")
                    print()

                    # Save to local config
                    save_saved_config({
                        "admin_last_token": token,
                        "admin_last_node_id": node_id,
                    })

                    return 0
                else:
                    print(f"  [!!] Failed: HTTP {resp.status_code}")
                    print(f"       {resp.text[:200]}")
                    return 1
        except Exception as e:
            print(f"  [!!] Error: {e}")
            return 1

    return asyncio.run(_run())


def cmd_disconnect(args):
    """Disconnect from desktop AitherOS mesh."""
    import asyncio

    async def _run():
        from adk.elysium_connect import disconnect_from_desktop

        print()
        print("  Disconnecting from desktop mesh...")

        result = await disconnect_from_desktop()

        if result.get("mesh_left"):
            print("  [OK] Left mesh")
        if result.get("wireguard_down"):
            print("  [OK] WireGuard tunnel torn down")
        if result.get("config_cleared"):
            print("  [OK] Elysium config cleared")

        print("  Done.")
        print()
        return 0

    return asyncio.run(_run())


def cmd_jobs(args) -> int:
    """Manage background jobs.

    LOCAL by default (jobs run on THIS machine, tracked in ~/.aither/jobs.db);
    pass --remote to operate on cloud expeditions via genesis/portal instead.
    """
    import asyncio

    jobs_cmd = getattr(args, "jobs_command", None)
    remote = bool(getattr(args, "remote", False))

    # Local engine subcommands (no server required).
    if jobs_cmd == "run":
        return _jobs_run_local(args)
    elif jobs_cmd == "start":
        return _jobs_start_local(args)
    elif jobs_cmd == "cancel":
        return _jobs_cancel_local(args)
    elif jobs_cmd == "sync":
        return _jobs_sync_local(args)
    elif jobs_cmd == "_exec":
        from adk.local_jobs import _execute
        _execute(args.id)
        return 0

    # Read/steer: remote (cloud) when --remote, else the local store.
    if jobs_cmd == "list":
        return asyncio.run(_jobs_list(args)) if remote else _jobs_list_local(args)
    elif jobs_cmd == "status":
        return asyncio.run(_jobs_status(args)) if remote else _jobs_status_local(args)
    elif jobs_cmd == "steer":
        return asyncio.run(_jobs_steer(args)) if remote else _jobs_steer_local(args, "append")
    elif jobs_cmd == "hint":
        return asyncio.run(_jobs_hint(args)) if remote else _jobs_steer_local(args, "hint")
    elif jobs_cmd == "watch":
        return asyncio.run(_jobs_watch(args))  # SSE watch is cloud-only
    else:
        print("Usage: adk jobs [run|start|list|status|steer|hint|cancel|watch|sync]")
        print("  Local by default; add --remote to list/status/steer against the cloud.")
        return 1


# ── Local job engine handlers (~/.aither/jobs.db) ─────────────────────────────

def _jobs_run_local(args) -> int:
    """Run a job locally in the foreground and print its result."""
    from adk.local_jobs import run_foreground
    query = " ".join(args.query) if isinstance(args.query, list) else args.query
    print(f"  Running locally: {query[:70]}")
    row = run_foreground(query, agent=getattr(args, "agent", "aither"))
    status = row.get("status", "?")
    if status == "completed":
        print(f"\n  [done] job {row.get('id', '')[:8]}\n")
        print(row.get("result", "") or "  (no output)")
    else:
        print(f"  [{status}] {row.get('error', '') or ''}")
    return 0 if status == "completed" else 1


def _jobs_start_local(args) -> int:
    """Start a local job in the background (detached) and return its id."""
    from adk.local_jobs import spawn
    query = " ".join(args.query) if isinstance(args.query, list) else args.query
    jid = spawn(query, agent=getattr(args, "agent", "aither"))
    print(f"  Started local job {jid[:8]} in the background.")
    print(f"  Status: adk jobs status {jid[:8]}   ·   Cancel: adk jobs cancel {jid[:8]}")
    return 0


def _jobs_list_local(args) -> int:
    """List local jobs from ~/.aither/jobs.db."""
    from adk.local_jobs import get_store
    from adk.jobs_render import render_job_list
    jobs = get_store().list()
    if not jobs:
        print("Next: run `adk jobs start \"<task>\"` (no local jobs yet)")
        return 0
    for line in render_job_list(jobs, show_all=bool(getattr(args, "all", False))):
        print(line)
    return 0


def _jobs_status_local(args) -> int:
    """Show a local job's status + result."""
    from adk.local_jobs import get_store
    from adk.jobs_render import render_local_status
    job = get_store().get(args.id)
    if not job:
        print(f"Next: run `adk jobs list` (no local job {args.id}; "
              "add --remote for a cloud expedition)")
        return 1
    for line in render_local_status(job):
        print(line)
    return 0


def _jobs_steer_local(args, action: str) -> int:
    """Queue a steering/hint nudge for a running local job."""
    from adk.local_jobs import steer
    ok = steer(args.id, args.message, action)
    print(f"  {'Steered' if ok else 'Job not found:'} {args.id}" + ("" if ok else ""))
    return 0 if ok else 1


def _jobs_cancel_local(args) -> int:
    """Cancel a running local job."""
    from adk.local_jobs import cancel
    ok = cancel(args.id)
    print(f"  {'Cancelled' if ok else 'Not cancellable (missing or already finished):'} {args.id}")
    return 0 if ok else 1


def _jobs_sync_local(args) -> int:
    """Push a local job up to the portal, or pull its remote status back."""
    from adk.local_jobs import pull, push
    if args.direction == "push":
        res = push(args.id)
        if res.get("ok"):
            print(f"  Pushed local job {args.id} → portal expedition {res.get('remote_id', '')[:8]}")
            return 0
        print(f"  Push failed: {res.get('error')}")
        return 1
    else:
        res = pull(args.id)
        if res.get("ok"):
            print(f"  Pulled: local job {args.id} is now '{res.get('status')}'")
            return 0
        print(f"  Pull failed: {res.get('error')}")
        return 1


async def _jobs_list(args) -> int:
    """List all jobs and expeditions."""
    import httpx

    genesis_url = os.environ.get(
        "AITHER_GENESIS_URL", os.environ.get("AITHER_URL", "http://localhost:8001")
    )

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{genesis_url.rstrip('/')}/expedition/list")
            if resp.status_code == 200:
                data = resp.json()
                expeditions = data.get("expeditions", [])

                if not expeditions:
                    print("Nothing needs you. No cloud expeditions.")
                    return 0

                from adk.jobs_render import render_job_list
                for line in render_job_list(expeditions, remote=True,
                                            show_all=bool(getattr(args, "all", False))):
                    print(line)
                return 0
            elif resp.status_code == 404:
                print("  Error: Genesis /expedition/list not found (404)")
                return 1
            else:
                print(
                    f"  Error: HTTP {resp.status_code} from {genesis_url}"
                )
                return 1
    except Exception as e:
        print(f"  Error: Could not reach Genesis at {genesis_url}")
        print(f"         {e}")
        return 1


async def _jobs_status(args) -> int:
    """Show status of a job."""
    import httpx

    genesis_url = os.environ.get(
        "AITHER_GENESIS_URL", os.environ.get("AITHER_URL", "http://localhost:8001")
    )
    exp_id = args.id

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Get expedition status
            status_resp = await client.get(
                f"{genesis_url.rstrip('/')}/expedition/{exp_id}/status"
            )
            if status_resp.status_code == 404:
                print(f"  Error: Expedition '{exp_id}' not found")
                return 1
            elif status_resp.status_code != 200:
                print(
                    f"  Error: HTTP {status_resp.status_code} from {genesis_url}"
                )
                return 1

            status_data = status_resp.json()

            # Get expedition tasks
            tasks_resp = await client.get(
                f"{genesis_url.rstrip('/')}/expedition/{exp_id}/tasks"
            )
            tasks = []
            if tasks_resp.status_code == 200:
                tasks = tasks_resp.json().get("tasks", [])

            from adk.jobs_render import render_expedition_status
            for line in render_expedition_status(
                    exp_id, status_data, tasks, show_all=bool(getattr(args, "all", False))):
                print(line)
            return 0
    except Exception as e:
        print(f"  Error: Could not reach Genesis at {genesis_url}")
        print(f"         {e}")
        return 1


async def _jobs_steer(args) -> int:
    """Send a follow-up message to a job."""
    import httpx

    genesis_url = os.environ.get(
        "AITHER_GENESIS_URL", os.environ.get("AITHER_URL", "http://localhost:8001")
    )
    exp_id = args.id
    message = args.message

    if not message:
        print("  Error: message is required")
        return 1

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{genesis_url.rstrip('/')}/expedition/{exp_id}/steer",
                json={"message": message, "action": "append"},
            )
            if resp.status_code == 404:
                print(f"  Error: Expedition '{exp_id}' not found")
                return 1
            elif resp.status_code == 400:
                print("  Error: Invalid request (400)")
                return 1
            elif resp.status_code in (200, 201):
                data = resp.json()
                print(f"  [OK] Message sent to {exp_id}")
                if data.get("status"):
                    print(f"       Status: {data['status']}")
                return 0
            else:
                print(
                    f"  Error: HTTP {resp.status_code} from {genesis_url}"
                )
                return 1
    except Exception as e:
        print(f"  Error: Could not reach Genesis at {genesis_url}")
        print(f"         {e}")
        return 1


async def _jobs_hint(args) -> int:
    """Send an invisible hint to a job."""
    import httpx

    genesis_url = os.environ.get(
        "AITHER_GENESIS_URL", os.environ.get("AITHER_URL", "http://localhost:8001")
    )
    exp_id = args.id
    message = args.message

    if not message:
        print("  Error: message is required")
        return 1

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{genesis_url.rstrip('/')}/expedition/{exp_id}/steer",
                json={"message": message, "action": "hint"},
            )
            if resp.status_code == 404:
                print(f"  Error: Expedition '{exp_id}' not found")
                return 1
            elif resp.status_code == 400:
                print("  Error: Invalid request (400)")
                return 1
            elif resp.status_code in (200, 201):
                data = resp.json()
                print(f"  [OK] Hint sent to {exp_id}")
                if data.get("status"):
                    print(f"       Status: {data['status']}")
                return 0
            else:
                print(
                    f"  Error: HTTP {resp.status_code} from {genesis_url}"
                )
                return 1
    except Exception as e:
        print(f"  Error: Could not reach Genesis at {genesis_url}")
        print(f"         {e}")
        return 1


async def _jobs_watch(args) -> int:
    """Watch a job's progress in real-time via SSE."""
    import httpx

    genesis_url = os.environ.get(
        "AITHER_GENESIS_URL", os.environ.get("AITHER_URL", "http://localhost:8001")
    )
    exp_id = args.id

    try:
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream(
                "GET",
                f"{genesis_url.rstrip('/')}/expedition/{exp_id}/stream",
            ) as resp:
                if resp.status_code == 404:
                    print(f"  Error: Expedition '{exp_id}' not found")
                    return 1
                elif resp.status_code != 200:
                    print(
                        f"  Error: HTTP {resp.status_code} from {genesis_url}"
                    )
                    return 1

                print(f"\n  Watching expedition {exp_id}...")
                print("  " + "=" * 70)

                try:
                    async for line in resp.aiter_lines():
                        if not line or line.startswith(":"):
                            # Skip empty lines and comments
                            continue
                        if line.startswith("data: "):
                            # Parse SSE data line
                            data_str = line[6:].strip()
                            if data_str:
                                try:
                                    import json as _json

                                    data = _json.loads(data_str)
                                    # Print event details
                                    event_type = data.get("type", "event")
                                    msg = data.get("message", "")
                                    if msg:
                                        print(f"  [{event_type}] {msg}")
                                except (ValueError, AttributeError):
                                    # Fallback for unparseable JSON
                                    print(f"  {data_str}")
                except KeyboardInterrupt:
                    print("\n  Watching stopped.")
                    return 0

                print("  " + "=" * 70)
                return 0
    except Exception as e:
        print("  Error: Could not watch expedition")
        print(f"         {e}")
        return 1


def _cmd_cron(args) -> int:
    """Handle `adk cron` subcommands."""
    sub = getattr(args, "cron_command", None)
    try:
        from adk.cron import CronScheduler
    except ImportError:
        print("Cron module not available.")
        return 1

    sched = CronScheduler()

    if sub == "list" or sub is None:
        jobs = sched.list_jobs()
        if not jobs:
            print("No cron jobs configured.")
            return 0
        print(f"{'Name':<30} {'Expression':<20} {'Enabled'}")
        print("-" * 60)
        for j in jobs:
            print(f"{j.name:<30} {j.expression:<20} {'yes' if j.enabled else 'no'}")
        return 0

    if sub == "add":
        expr = args.expression
        name = args.task_name
        # Register a placeholder -- actual task binding happens programmatically
        sched.add(expr, task=None, name=name)
        print(f"Added cron job '{name}' with schedule: {expr}")
        print("Note: bind a task function programmatically via CronScheduler.add()")
        return 0

    if sub == "remove":
        if sched.remove(args.name):
            print(f"Removed cron job '{args.name}'")
        else:
            print(f"Job '{args.name}' not found")
        return 0

    print("Usage: adk cron [list|add|remove]")
    return 1


def _cmd_addon(args) -> int:
    """Handle `adk addon` subcommands."""
    import asyncio

    sub = getattr(args, "addon_command", None)

    if sub == "list" or sub is None:
        from adk.addon_manager import load_all_manifests, AddonManager
        manifests = load_all_manifests()
        mgr = AddonManager()
        states = {s.get("addon_id"): s for s in [inst.to_dict() for inst in asyncio.run(mgr.status())]}

        if not manifests:
            print("No addon manifests found.")
            return 0

        print(f"{'Addon':<20} {'Type':<10} {'Port':<7} {'Plan':<12} {'Status':<10} {'Pack'}")
        print("-" * 80)
        for m in manifests:
            aid = m["id"]
            state = states.get(aid, {})
            status = state.get("status", "disabled")
            health = " (healthy)" if state.get("health_ok") else ""
            print(
                f"{aid:<20} {m.get('type', '?'):<10} {m.get('default_port', '?'):<7} "
                f"{m.get('requires_plan', 'free'):<12} {status + health:<10} "
                f"{m.get('pack_id', '-')}"
            )
        return 0

    elif sub == "enable":
        from adk.addon_manager import AddonManager
        addon_id = args.addon_id
        config = {}
        if getattr(args, "endpoint", None):
            config["endpoint"] = args.endpoint
        mgr = AddonManager()
        try:
            inst = asyncio.run(mgr.enable(addon_id, config=config))
            print(f"Addon {addon_id} enabled")
            print(f"  Status:   {inst.status}")
            print(f"  Endpoint: {inst.endpoint}")
            print(f"  Health:   {'OK' if inst.health_ok else 'checking...'}")
            if inst.error_message:
                print(f"  Error:    {inst.error_message}")
        except ValueError as e:
            print(f"Error: {e}")
            return 1
        except Exception as e:
            print(f"Failed to enable {addon_id}: {e}")
            return 1
        return 0

    elif sub == "disable":
        from adk.addon_manager import AddonManager
        mgr = AddonManager()
        asyncio.run(mgr.disable(args.addon_id))
        print(f"Addon {args.addon_id} disabled")
        return 0

    elif sub == "status":
        from adk.addon_manager import AddonManager
        mgr = AddonManager()
        addon_id = getattr(args, "addon_id", None)
        instances = asyncio.run(mgr.status(addon_id))
        if not instances:
            print("No addons enabled." if not addon_id else f"Addon {addon_id} not found.")
            return 0
        for inst in instances:
            print(f"Addon: {inst.addon_id}")
            print(f"  Status:    {inst.status}")
            print(f"  Type:      {inst.addon_type}")
            print(f"  Endpoint:  {inst.endpoint}")
            print(f"  Health:    {'OK' if inst.health_ok else 'FAIL'}")
            if inst.container_id:
                print(f"  Container: {inst.container_id[:12]}")
            if inst.error_message:
                print(f"  Error:     {inst.error_message}")
            print()
        return 0

    elif sub == "logs":
        from adk.addon_manager import AddonManager, _load_state
        state = _load_state()
        addon_state = state.get(args.addon_id, {})
        cid = addon_state.get("container_id", "")
        if not cid:
            print(f"No container found for {args.addon_id}")
            return 1
        from adk.addon_docker import container_logs
        lines = getattr(args, "lines", 100)
        print(container_logs(cid, tail=lines))
        return 0

    elif sub == "update":
        from adk.addon_manager import AddonManager, _load_state, load_addon_manifest
        from adk.addon_docker import pull_image
        state = _load_state()
        if not state:
            print("No addons enabled.")
            return 0
        for addon_id, s in state.items():
            manifest = load_addon_manifest(addon_id)
            if not manifest or manifest.get("type") != "docker":
                continue
            image = manifest.get("image", "")
            if image:
                print(f"Pulling latest: {image}")
                try:
                    pull_image(image)
                    print(f"  Updated {addon_id}")
                except Exception as e:
                    print(f"  Failed: {e}")
        return 0

    else:
        print("Usage: adk addon [list|enable|disable|status|logs|update]")
        return 1


def _load_pack_catalog(genesis_url: str) -> list[dict]:
    """Load pack catalog: Genesis API first, bundled offline catalog as fallback.

    The bundled catalog at ``adk/data/packs_catalog.json`` is auto-generated
    from ``AitherOS/config/packs_catalog.yaml`` by the ADK sync workflow.
    This ensures ``adk pack list`` and ``adk pack search`` always work,
    even without internet or a running Genesis.
    """
    catalog: list[dict] = []
    receipt = {"source": "", "tried": [], "bundled_at": 0.0}

    # Try Genesis: every candidate base, with the caller's bearer. The old call
    # sent no credential and asked one host; behind the bridge that is a 401, and
    # the 401 was swallowed, so `pack list` silently showed the bundled catalogue
    # (23 packs, each "available") while the live one held 58.
    try:
        from adk import pack_remote
        catalog, source, tried = pack_remote.fetch_catalog(genesis_url)
        receipt["tried"] = tried
        if source:
            receipt["source"] = f"live:{source}"
    except Exception as exc:  # noqa: BLE001 - the bundled catalogue still answers
        receipt["tried"] = [f"{type(exc).__name__}: {exc}"]

    # Fallback: bundled offline catalog
    if not catalog:
        try:
            bundled = Path(__file__).parent / "data" / "packs_catalog.json"
            if bundled.exists():
                catalog = json.loads(bundled.read_text(encoding="utf-8")).get("packs", [])
                receipt["source"] = "bundled"
                receipt["bundled_at"] = bundled.stat().st_mtime
        except Exception:
            pass

    _PACK_CATALOG_RECEIPT.clear()
    _PACK_CATALOG_RECEIPT.update(receipt)
    return catalog


#: Where the last ``_load_pack_catalog`` answer came from: ``source`` is
#: ``live:<base>``, ``bundled`` or "" (nothing), ``tried`` one line per attempt.
_PACK_CATALOG_RECEIPT: dict = {}


def _pack_catalog_source_line() -> str:
    """One line saying what the pack listing counted and how fresh it is."""
    import time as _time
    rec = _PACK_CATALOG_RECEIPT
    source = str(rec.get("source") or "")
    if source.startswith("live:"):
        return f"source: live catalogue at {source[5:]}"
    why = "; ".join(str(t) for t in (rec.get("tried") or [])[-2:]) or "no catalogue host answered"
    if source == "bundled":
        age = max(0, int(_time.time() - float(rec.get("bundled_at") or 0)))
        return (f"source: the catalogue bundled with this kit ({age // 86400}d old), "
                f"NOT the live one ({why}). Sign in with `adk login` to read it.")
    return f"source: none ({why})"


def _record_pack_lock(pack_id: str, **row) -> None:
    """Write the add-on lock row for a Library install. A lock failure is reported, never
    fatal: the pack is already on disk, and refusing it now would leave it installed AND
    unrecorded."""
    try:
        from adk.addon_lock import record_install
        record_install("library", pack_id, **row)
    except (OSError, ValueError) as exc:
        print(f"warning: could not record {pack_id!r} in the pack lockfile: {exc}")


def _local_marker_sha(target: Path) -> str:
    """The sha256 ``install_local`` wrote into the pack's local-install marker."""
    from adk.pack_author import LOCAL_MARKER
    try:
        text = (target / LOCAL_MARKER).read_text(encoding="utf-8")
    except OSError:
        return ""
    for word in text.split():
        if word.startswith("sha256="):
            return word[len("sha256="):]
    return ""


def _local_pack_manifests() -> dict:
    """Every pack the loader can see on THIS machine (bundled, in-repo, installed)."""
    try:
        from adk.tool_pack_loader import ToolPackLoader
        return dict(ToolPackLoader(enforce_entitlements=False).discover())
    except Exception:  # noqa: BLE001 - no loader = nothing local, never a crash
        return {}


def _addons_install(ref: str, *, replace: bool = False, allow_community: bool = False):
    """adk.addons.install -- the one resolver every surface uses (seam for tests)."""
    from adk import addons
    return addons.install(ref, replace=replace, allow_community=allow_community)


def _print_addon_result(res, as_json: bool = False) -> int:
    """Print an :class:`adk.addons.Result` (one JSON object with *as_json*).

    Returns the exit code: 0 ok, 1 not.
    """
    if as_json:
        print(json.dumps(res.to_dict(), default=str))
        return 0 if res.ok else 1
    if res.ok:
        row = res.record or {}
        print(f"{res.kind}:{res.id} {res.detail}")
        if row:
            print(f"  recorded: v{row.get('version')} ({row.get('trust')}) from "
                  f"{row.get('source')}, sha256 {str(row.get('sha256'))[:16]}... "
                  f"({row.get('hash_of')})")
        if res.next:
            print("Next:")
            for line in str(res.next).splitlines():
                print(f"  {line}")
        return 0
    print(f"{res.kind + ':' if res.kind else ''}{res.id}: {res.detail}")
    if res.next:
        print(f"  hint: {res.next}")
    return 1


_PACK_ALLOWED_SCHEDULE_EXECUTORS = frozenset({"session", "agent", "awrun", "http"})


def _read_manifest_from_local_ref(pack_ref: str) -> tuple[dict | None, str | None]:
    """Read `.toolpack.yaml` from a local `.tar.gz`/`.tgz` bundle or pack directory.

    Returns ``(manifest_dict, error)``. ``(None, None)`` means *pack_ref* is not a
    local bundle or pack directory.
    """
    import tarfile
    import yaml
    from adk.pack_author import MANIFEST, is_local_bundle

    path = Path(pack_ref).expanduser()
    if is_local_bundle(pack_ref):
        try:
            with tarfile.open(path) as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    parts = Path(member.name).parts
                    if parts and parts[-1] == MANIFEST and len(parts) <= 2:
                        fh = tf.extractfile(member)
                        if fh is None:
                            continue
                        data = yaml.safe_load(fh.read().decode("utf-8"))
                        if isinstance(data, dict):
                            return data, None
                        return None, f"{MANIFEST} in {path.name} is not a mapping"
        except (OSError, tarfile.TarError, UnicodeDecodeError, yaml.YAMLError) as exc:
            return None, f"cannot read {path.name}: {exc}"
        return None, f"{MANIFEST} not found in {path.name}"

    if path.is_dir() and (path / MANIFEST).is_file():
        try:
            data = yaml.safe_load((path / MANIFEST).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            return None, f"cannot read {path / MANIFEST}: {exc}"
        if not isinstance(data, dict):
            return None, f"{path / MANIFEST} is not a mapping"
        return data, None

    return None, None


def _find_pack_manifest_path(pack_id: str, installed_dir: Path | None = None) -> Path | None:
    """Locate the installed `.toolpack.yaml` for *pack_id*, or None."""
    from adk.pack_author import MANIFEST

    if installed_dir is not None:
        candidate = installed_dir / MANIFEST
        if candidate.is_file():
            return candidate

    home_candidate = Path.home() / ".aitheros" / "packs" / pack_id / MANIFEST
    if home_candidate.is_file():
        return home_candidate

    manifest_obj = _local_pack_manifests().get(pack_id)
    if manifest_obj is not None:
        for attr in ("source_dir", "pack_dir", "root", "path", "directory"):
            raw = getattr(manifest_obj, attr, None)
            if not raw:
                continue
            p = Path(raw)
            if p.is_file() and p.name == MANIFEST:
                return p
            if p.is_dir() and (p / MANIFEST).is_file():
                return p / MANIFEST
    return None


def _validate_pack_schedules(
    pack_id: str,
    manifest: dict | None,
    *,
    require_run_fields: bool = True,
) -> tuple[list[dict], str | None]:
    """Validate declarative `schedules:` entries in `.toolpack.yaml`.

    Platform-first safety gate: refuses ``shell`` and ``python`` executors; only
    allows ``session``, ``agent``, ``awrun``, and ``http``.
    """
    if not isinstance(manifest, dict):
        return [], None
    raw = manifest.get("schedules")
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return [], f"Pack '{pack_id}' manifest `schedules` must be a list"

    validated: list[dict] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            return [], f"Pack '{pack_id}' schedule #{idx + 1} must be a mapping"
        name = str(entry.get("name") or "").strip()
        if not name:
            return [], f"Pack '{pack_id}' schedule #{idx + 1} is missing `name`"
        executor = str(entry.get("executor") or "session").strip().lower()
        if executor not in _PACK_ALLOWED_SCHEDULE_EXECUTORS:
            allowed = ", ".join(sorted(_PACK_ALLOWED_SCHEDULE_EXECUTORS))
            return [], (
                f"Refusing schedule '{name}' in pack '{pack_id}': executor "
                f"'{executor}' is not allowed (allowed: {allowed})"
            )
        if require_run_fields:
            every = str(entry.get("every") or "").strip()
            run_cmd = str(entry.get("run") or "").strip()
            if not every or not run_cmd:
                return [], (
                    f"Pack '{pack_id}' schedule '{name}' requires non-empty `every` and `run`"
                )
        validated.append(entry)
    return validated, None


def _sync_pack_schedules(pack_id: str, schedules: list[dict], *, enable: bool) -> int:
    """Sync declarative `.toolpack.yaml` `schedules:` into `awrise` (fail-soft if absent)."""
    import shutil
    import subprocess

    if not schedules:
        return 0

    awrise_bin = shutil.which("awrise")
    if not awrise_bin:
        print(
            f"warning: 'awrise' is not installed on PATH; skipping sync of "
            f"{len(schedules)} schedule(s) for '{pack_id}'."
        )
        return 0

    if not enable:
        disabled: list[str] = []
        for sched in schedules:
            name = str(sched.get("name") or "").strip()
            if not name:
                continue
            proc = subprocess.run(
                [awrise_bin, "disable", "--name", name],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0:
                disabled.append(name)
            else:
                detail = (proc.stderr or proc.stdout or "").strip()
                print(f"warning: awrise disable '{name}' returned {proc.returncode}: {detail}")
        if disabled:
            print(
                f"Disabled {len(disabled)} awrise schedule(s) for '{pack_id}': "
                + ", ".join(disabled)
            )
        return 0

    existing_jobs: set[str] = set()
    listed = subprocess.run(
        [awrise_bin, "list", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if listed.returncode == 0 and listed.stdout.strip():
        try:
            parsed = json.loads(listed.stdout)
            if isinstance(parsed, dict):
                existing_jobs = {str(k) for k in parsed.keys()}
            elif isinstance(parsed, list):
                existing_jobs = {
                    str(item["name"])
                    for item in parsed
                    if isinstance(item, dict) and item.get("name")
                }
        except ValueError:
            pass

    synced: list[str] = []
    for sched in schedules:
        name = str(sched["name"]).strip()
        every = str(sched["every"]).strip()
        run_cmd = str(sched["run"]).strip()
        executor = str(sched.get("executor") or "session").strip().lower()
        permission_mode = str(sched.get("permission_mode") or "default").strip()
        timeout_val = sched.get("timeout", sched.get("timeout_s"))
        at_val = sched.get("at")
        missed_val = sched.get("missed")
        cwd_raw = sched.get("cwd")
        cwd_val = str(Path(str(cwd_raw)).expanduser()) if cwd_raw else None
        report_relay = sched.get("report_relay", "#decisions")
        card_after = sched.get("card_after", 3)

        bearer_raw = sched.get("bearer_file")
        if bearer_raw:
            bearer_file: str | None = str(Path(str(bearer_raw)).expanduser())
        elif executor == "session":
            default_token = Path.home() / ".aither" / "harness_token"
            bearer_file = str(default_token) if default_token.is_file() else None
        else:
            bearer_file = None

        def _update_existing() -> int:
            set_args = [
                f"every={every}",
                f"run={run_cmd}",
                f"executor={executor}",
            ]
            if executor == "session" and permission_mode:
                set_args.append(f"permission_mode={permission_mode}")
            if bearer_file:
                set_args.append(f"bearer_file={bearer_file}")
            if timeout_val is not None and str(timeout_val).strip():
                set_args.append(f"timeout_s={int(timeout_val)}")
            if at_val is not None and str(at_val).strip():
                set_args.append(f"at={str(at_val).strip()}")
            if missed_val is not None and str(missed_val).strip():
                set_args.append(f"missed={str(missed_val).strip()}")
            if cwd_val:
                set_args.append(f"cwd={cwd_val}")
            if report_relay is not None and str(report_relay).strip():
                set_args.append(f"report.relay={str(report_relay).strip()}")
            if card_after is not None and str(card_after).strip() != "":
                set_args.append(f"report.card_after={int(card_after)}")

            p_set = subprocess.run(
                [awrise_bin, "set", "--name", name, *set_args],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if p_set.returncode != 0:
                detail = (p_set.stderr or p_set.stdout or "").strip()
                print(f"error: awrise set '{name}' failed: {detail}")
                return 1
            p_en = subprocess.run(
                [awrise_bin, "enable", "--name", name],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if p_en.returncode != 0:
                detail = (p_en.stderr or p_en.stdout or "").strip()
                print(f"error: awrise enable '{name}' failed: {detail}")
                return 1
            return 0

        if name in existing_jobs:
            if _update_existing() != 0:
                return 1
            synced.append(name)
            continue

        add_cmd = [
            awrise_bin, "add",
            "--name", name,
            "--every", every,
            "--run", run_cmd,
            "--executor", executor,
        ]
        if executor == "session" and permission_mode:
            add_cmd += ["--permission-mode", permission_mode]
        if bearer_file:
            add_cmd += ["--bearer-file", bearer_file]
        if timeout_val is not None and str(timeout_val).strip():
            add_cmd += ["--timeout", str(int(timeout_val))]
        if at_val is not None and str(at_val).strip():
            add_cmd += ["--at", str(at_val).strip()]
        if missed_val is not None and str(missed_val).strip():
            add_cmd += ["--missed", str(missed_val).strip()]
        if cwd_val:
            add_cmd += ["--cwd", cwd_val]
        if report_relay is not None and str(report_relay).strip():
            add_cmd += ["--report-relay", str(report_relay).strip()]
        if card_after is not None and str(card_after).strip() != "":
            add_cmd += ["--card-after", str(int(card_after))]

        p_add = subprocess.run(add_cmd, capture_output=True, text=True, timeout=30)
        if p_add.returncode != 0:
            combined = f"{p_add.stderr or ''} {p_add.stdout or ''}".lower()
            if "already exists" in combined:
                if _update_existing() != 0:
                    return 1
            else:
                detail = (p_add.stderr or p_add.stdout or "").strip()
                print(f"error: awrise add '{name}' failed: {detail}")
                return 1
        synced.append(name)

    if synced:
        print(
            f"Armed {len(synced)} awrise schedule(s) for '{pack_id}': "
            + ", ".join(synced)
        )
    return 0


def _cmd_pack_enable(pack_id: str, *, enable: bool, allow_community: bool = False) -> int:
    """``adk pack enable|disable <id|bundle|dir>``.

    Enable supports a single-command workflow:
    - When *pack_id* is a local ``.tar.gz``/``.tgz`` bundle or a pack directory
      containing ``.toolpack.yaml``, installs/replaces it first and resolves its
      canonical manifest ``id``.
    - Otherwise resolves the id across awpack, Library and awnode ext
      (``adk.addons``), installing it when missing.
    - Adds/removes the pack from ``required_packs`` in ``~/.aither/config.yaml``.
    - Syncs any declarative ``schedules:`` in ``.toolpack.yaml`` into ``awrise``
      (arming/updating on enable, disabling on disable).
    """
    import tempfile
    import yaml
    from adk.addon_lock import lookup
    from adk.pack_author import MANIFEST, build, install_local, is_local_bundle

    saved = load_saved_config()
    enabled = [p for p in (saved.get("required_packs") or []) if p]
    bare = pack_id.split(":", 1)[1] if pack_id.split(":", 1)[0] in (
        "awpack", "library", "ext", "awnode-ext", "community") else pack_id

    if not enable:
        if bare not in enabled:
            print(f"Pack '{bare}' is not enabled")
            return 1
        manifest_path = _find_pack_manifest_path(bare)
        schedules: list[dict] = []
        if manifest_path is not None:
            try:
                manifest_data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
                schedules, _err = _validate_pack_schedules(
                    bare, manifest_data, require_run_fields=False
                )
            except (OSError, UnicodeDecodeError, yaml.YAMLError):
                schedules = []
        save_saved_config({"required_packs": [p for p in enabled if p != bare]})
        _sync_pack_schedules(bare, schedules, enable=False)
        hub_reloaded = _reload_aw_hub_toolpacks()
        if hub_reloaded:
            print(f"Pack '{bare}' disabled. aw-hub toolpacks reloaded.")
        else:
            print(f"Pack '{bare}' disabled. Restart the agent to drop its tools.")
        return 0

    installed_dir: Path | None = None
    local_manifest, local_err = _read_manifest_from_local_ref(pack_id)
    if local_err:
        print(f"install failed: {local_err}")
        return 1

    kind: str | None = None
    if local_manifest is not None:
        local_id = str(local_manifest.get("id") or bare).strip()
        tier = str(local_manifest.get("tier") or "free").strip().lower()
        if tier == "community" and not allow_community:
            print(
                f"Pack '{local_id}' is a community pack. "
                "Re-run with --allow-community to install and enable it."
            )
            return 1
        # Validate declarative schedules BEFORE modifying disk/config.
        schedules_pre, sched_err = _validate_pack_schedules(
            local_id, local_manifest, require_run_fields=True
        )
        if sched_err:
            print(sched_err)
            return 1

        src_path = Path(pack_id).expanduser()
        try:
            if is_local_bundle(pack_id):
                target = install_local(src_path)
            else:
                with tempfile.TemporaryDirectory() as tmp:
                    built = build(src_path, out_dir=tmp)
                    target = install_local(built.tarball)
        except (OSError, ValueError) as exc:
            print(f"install failed: {exc}")
            return 1

        bare = target.name
        installed_dir = target
        kind = "library"
        _record_pack_lock(
            target.name,
            version=str(local_manifest.get("version") or "local"),
            source=f"file:{src_path.name}",
            sha256=_local_marker_sha(target),
            trust="local",
            hash_of="tarball",
            dest=str(target),
        )
        print(f"Pack installed from {src_path.name} to {target}")
    else:
        row = lookup(bare)
        kind = (row or {}).get("kind")
        if row is None and bare not in _local_pack_manifests():
            print(f"'{bare}' is not installed; installing it first.")
            res = _addons_install(pack_id, allow_community=allow_community)
            if _print_addon_result(res):
                return 1
            kind = res.kind
            if getattr(res, "id", None):
                bare = str(res.id)

    if kind == "awnode-ext":
        from adk.addons import _brick
        rc, out, err = _brick("awnode", ["ext", "start", bare], timeout=300)
        print((out or err).strip())
        return 0 if rc == 0 else 1

    manifest_path = _find_pack_manifest_path(bare, installed_dir=installed_dir)
    manifest_data: dict | None = local_manifest
    if manifest_data is None and manifest_path is not None:
        try:
            loaded = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest_data = loaded
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            print(f"warning: could not read {manifest_path}: {exc}")

    schedules, sched_err = _validate_pack_schedules(
        bare, manifest_data, require_run_fields=True
    )
    if sched_err:
        print(sched_err)
        return 1

    if bare not in enabled:
        enabled.append(bare)
        save_saved_config({"required_packs": enabled})

    if _sync_pack_schedules(bare, schedules, enable=True) != 0:
        return 1

    hub_reloaded = _reload_aw_hub_toolpacks()
    if hub_reloaded:
        print(f"Pack '{bare}' enabled. aw-hub toolpacks reloaded — tools are live over MCP.")
    else:
        print(f"Pack '{bare}' enabled. Its tools load on the agent's next start or "
              "`adk pack` reload.")
    return 0


def _reload_aw_hub_toolpacks() -> bool:
    """Best-effort reload of the local aw-hub ``toolpacks`` brick after enable/disable."""
    import urllib.error
    import urllib.request
    hub_home = Path(os.environ.get("AW_HUB_HOME") or (Path.home() / ".aither" / "aw-hub"))
    token_path = hub_home / "token"
    if not token_path.is_file():
        return False
    try:
        token = token_path.read_text(encoding="utf-8").strip()
        if not token:
            return False
        port = int(os.environ.get("AW_HUB_PORT", "47933"))
        body = json.dumps({"brick": "toolpacks"}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/reload",
            data=body,
            headers={"Content-Type": "application/json", "X-Aw-Hub-Token": token},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=45) as resp:  # noqa: S310 -- loopback
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
            return (
                isinstance(data, dict)
                and bool(data.get("ok"))
                and not data.get("errors")
                and "toolpacks" in (data.get("reloaded") or [])
            )
    except urllib.error.URLError:
        return False
    except Exception as exc:
        print(f"Warning: aw-hub toolpacks reload failed: {exc}", file=sys.stderr)
        return False


def _pack_info_offline(pack_id: str, genesis_url: str) -> "dict | None":
    """``adk pack info`` without the per-pack route: the catalog ``pack list`` reads
    (Genesis, then the bundled catalog), then the manifest of a pack on this machine."""
    for entry in _load_pack_catalog(genesis_url):
        if entry.get("id") == pack_id:
            return dict(entry)
    m = _local_pack_manifests().get(pack_id)
    if m is None:
        # Not a Library pack: awpack or an awnode extension (the same resolver).
        from adk import addons as _addons
        hit, _down = _addons.resolve(pack_id)
        if hit is None:
            return None
        return {"id": hit.id, "name": hit.id, "version": hit.version or "?",
                "type": hit.kind, "tier": "free", "category": hit.kind,
                "description": hit.summary, "price_monthly_usd": 0}
    return {"id": m.id, "name": m.name, "version": m.version or "?",
            "type": "tool_pack", "tier": m.tier, "category": m.category,
            "description": m.description, "price_monthly_usd": 0,
            "mcp_modules": list(getattr(m, "mcp_tools", []) or [])}


def _cmd_fleet(args) -> int:
    """Create & manage a fleet of agents across runtimes (local | managed | hosted | cloud-run)."""
    import json as _json

    from adk.fleet_manager import FleetManager

    cmd = getattr(args, "fleet_command", None)

    # apply-pack targets a mesh agent through the running node's proxy, not the
    # FleetManager lifecycle store — handle it before constructing the manager.
    if cmd == "apply-pack":
        return _fleet_apply_pack(args)

    mgr = FleetManager()

    def _emit(obj, human):
        if getattr(args, "json_output", False):
            print(_json.dumps(obj, indent=2))
        else:
            print(human)

    if cmd == "create":
        opts = {
            "pack": args.pack or "",
            "port": args.port,
            "mcp_url": getattr(args, "mcp_url", "") or "",
            "model": args.model or "",
            "preset": getattr(args, "preset", "") or "",
            "brain": getattr(args, "brain", "") or "",
            "loop": getattr(args, "loop", "") or "",
            "hands": getattr(args, "hands", "") or "",
            "image": getattr(args, "image", "") or "",
            "agent_id": getattr(args, "agent_id", "") or "",
        }
        m = mgr.create(args.runtime, args.name, **{k: v for k, v in opts.items() if v != ""})
        status_icon = {"running": "✓", "pending_runtime": "…", "failed": "✗"}.get(m.status, "•")
        _emit(m.to_dict(),
              f"{status_icon} {m.runtime} agent '{m.name}' [{m.id}] → {m.status}"
              + (f"  {m.endpoint}" if m.endpoint else "")
              + (f"  {m.ref}" if m.ref else "")
              + (f"\n  error: {m.error}" if m.error else ""))
        return 1 if m.status == "failed" else 0

    if cmd == "list":
        members = mgr.list_members()
        if getattr(args, "json_output", False):
            print(_json.dumps([m.to_dict() for m in members], indent=2))
        elif not members:
            print("No fleet members. Create one: adk fleet create <name> --runtime managed --pack <id>")
        else:
            print(f"{'ID':<14}{'RUNTIME':<12}{'STATUS':<16}{'NAME'}")
            for m in members:
                print(f"{m.id:<14}{m.runtime:<12}{m.status:<16}{m.name}")
        return 0

    if cmd == "status":
        m = mgr.refresh(args.member_id)
        if m is None:
            _emit({"error": "not found"}, f"No fleet member '{args.member_id}'")
            return 1
        _emit(m.to_dict(), f"{m.id}  {m.runtime}  {m.status}  {m.name}"
              + (f"  {m.endpoint}" if m.endpoint else ""))
        return 0

    if cmd == "rm":
        ok = mgr.remove(args.member_id)
        print(f"Removed {args.member_id}" if ok else f"No fleet member '{args.member_id}'")
        return 0 if ok else 1

    if cmd == "connect-local":
        from adk.fleet_manager import connect_local_agent
        result = connect_local_agent(args.agent_name, args.mcp_url,
                                     token=getattr(args, "token", None))
        if result.get("ok"):
            endpoint_info = result.get("endpoint", {})
            human = f"✓ Registered local agent '{args.agent_name}' → {args.mcp_url}"
            if endpoint_info.get("name"):
                human += f"\n  name: {endpoint_info.get('name')}"
            if endpoint_info.get("auth_vault_key"):
                human += f"\n  auth (vault key): {endpoint_info.get('auth_vault_key')}"
            _emit(result, human)
            return 0
        else:
            error_msg = result.get("error", "unknown error")
            human = f"✗ Failed to register local agent: {error_msg}"
            _emit(result, human)
            return 1

    print("Usage: adk fleet {create|list|status|rm|connect-local}. See `adk fleet -h`.")
    return 1


def _cmd_instance(args) -> int:
    """`adk instance` — thin client of Genesis /v1/instances.

    Every verb prints the gateway's real answer. A 4xx/5xx is printed with its
    body and exits 1; nothing here 'gracefully degrades' into a pending state —
    that is how the old cloud-run driver hid a route that never existed.
    """
    import json as _json

    import httpx

    from adk.fleet_manager import _api_key, _gateway_base

    cmd = getattr(args, "instance_command", None)
    base = f"{_gateway_base()}/v1/instances"
    headers = {"Authorization": f"Bearer {_api_key()}"} if _api_key() else {}
    as_json = bool(getattr(args, "json_output", False))

    def _call(method: str, url: str, body: dict | None = None, timeout: float = 60.0):
        try:
            r = httpx.request(method, url, json=body, headers=headers, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - the transport error IS the answer
            print(f"✗ gateway unreachable ({_gateway_base()}): {exc}")
            return None
        try:
            data = r.json()
        except ValueError:
            data = {"raw": r.text[:400]}
        if r.status_code >= 400:
            print(f"✗ {method} {url} -> {r.status_code}")
            print(_json.dumps(data, indent=2)[:1500])
            return None
        return data

    def _show(inst: dict) -> None:
        if as_json:
            print(_json.dumps(inst, indent=2))
            return
        icon = {"ready": "✓", "provisioning": "…", "stopped": "■", "failed": "✗",
                "suspended": "⏸", "destroyed": "—"}.get(inst.get("status", ""), "•")
        print(f"{icon} {inst.get('id')}  {inst.get('name')}  {inst.get('status')}"
              f"  {inst.get('endpoint_url') or ''}")
        if inst.get("ready_ms", -1) >= 0:
            print(f"   ready in {inst['ready_ms']} ms · placement "
                  f"brain={inst.get('brain')} loop={inst.get('loop')} hands={inst.get('hands')}")
        if inst.get("error"):
            print(f"   error: {inst['error']}")

    if cmd == "create":
        body: dict = {"name": args.name, "preset": args.preset or "hosted"}
        for plane in ("brain", "loop", "hands"):
            if getattr(args, plane, ""):
                body[plane] = getattr(args, plane)
        if args.image:
            body["image"] = args.image
        env: dict = {}
        for kv in args.env or []:
            k, _, v = kv.partition("=")
            if k:
                env[k] = v
        if env:
            body["env"] = env
        data = _call("POST", base, body, timeout=180.0)
        if not data:
            return 1
        _show(data.get("instance") or {})
        return 0
    if cmd == "list":
        data = _call("GET", base)
        if data is None:
            return 1
        items = data.get("instances") or []
        if as_json:
            print(_json.dumps(items, indent=2))
        elif not items:
            print("No instances. Create one: adk instance create <name>")
        else:
            for inst in items:
                _show(inst)
        return 0
    if cmd in ("status", "connect", "stop", "start", "rm"):
        iid = args.instance_id
        if cmd == "status":
            data = _call("GET", f"{base}/{iid}")
            if data is None:
                return 1
            _show(data.get("instance") or {})
            return 0
        if cmd == "connect":
            data = _call("GET", f"{base}/{iid}/connect-info")
            if data is None:
                return 1
            print(_json.dumps(data, indent=2))
            return 0
        if cmd == "rm":
            data = _call("DELETE", f"{base}/{iid}", timeout=120.0)
        else:
            data = _call("POST", f"{base}/{iid}/{cmd}", timeout=180.0)
        if data is None:
            return 1
        _show(data.get("instance") or {})
        return 0
    print("Usage: adk instance {create|list|status|connect|stop|start|rm}. See `adk instance -h`.")
    return 1


def _cmd_pack(args) -> int:
    """Handle `adk pack` subcommands."""
    sub = getattr(args, "pack_command", None)
    if sub in ("new", "validate", "dev", "build", "keygen", "sign", "verify"):
        # Author verbs are local: no Genesis lookup, no network.
        from adk.pack_author import cli as _pack_author_cli
        return _pack_author_cli(sub, args)
    if sub in ("show", "apply"):
        # The v2 pack model is local: one loader reads every legacy shape on
        # disk (lib/packs/manifest.py). No Genesis lookup, no network.
        try:
            from lib.packs import manifest as _pack_manifest
        except Exception as exc:  # noqa: BLE001
            print(f"pack {sub} unavailable: {exc}")
            return 1
        if sub == "show":
            return _pack_manifest.show(getattr(args, "pack_id", ""))
        return _pack_manifest.apply_dry_run(
            getattr(args, "collection", ""),
            dry_run=bool(getattr(args, "dry_run", False)),
            as_json=bool(getattr(args, "json_output", False)),
        )
    genesis_url = _get_genesis_url()

    if sub == "publish":
        return _cmd_pack_publish(args, genesis_url)

    if sub == "list" or sub is None:
        # Fetch catalog: Genesis API → bundled offline catalog fallback
        catalog = _load_pack_catalog(genesis_url)

        # Check local packs: everything the loader can see on this machine
        # (bundled with the kit, in a monorepo beside it, installed under
        # ~/.aitheros/packs), not only the last of those.
        packs_dir = Path.home() / ".aitheros" / "packs"
        local_ids = set(_local_pack_manifests())
        if packs_dir.is_dir():
            for child in packs_dir.iterdir():
                if child.is_dir() and (child / ".toolpack.yaml").exists():
                    local_ids.add(child.name)

        # Merge local-only
        catalog_ids = {p["id"] for p in catalog}
        for lid in sorted(local_ids - catalog_ids):
            catalog.append({"id": lid, "name": lid, "version": "local", "tier": "free", "installed": True})

        for entry in catalog:
            if entry["id"] in local_ids:
                entry["installed"] = True

        if not catalog:
            print("No packs found.")
            return 0

        print(f"{'Pack':<25} {'Type':<12} {'Tier':<14} {'Status':<12} {'Version'}")
        print("-" * 75)
        for p in catalog:
            pid = p.get("id", "?")
            ver = p.get("version", "?")
            ptype = p.get("type", "?").replace("_pack", "").replace("_", " ")
            tier = p.get("tier", "free")
            installed = p.get("installed", False)
            status = "installed" if installed else "available"

            print(f"{pid:<25} {ptype:<12} {tier:<14} {status:<12} {ver}")
        n_here = sum(1 for p in catalog if p.get("installed"))
        print(f"\n{len(catalog)} pack(s): {len(catalog) - n_here} available in the "
              f"catalogue, {n_here} installed on this machine")
        print(_pack_catalog_source_line())
        print("(`adk catalog stats` shows catalogue, installed and gateway counts side by side)")
        return 0

    if sub == "search":
        query = getattr(args, "query", "") or ""
        # One resolver across awpack, Library, signed remote registry and awnode ext (adk.addons):
        # what search shows is exactly what `adk pack install <id>` will find, in the same order.
        from adk import addons as _addons
        search_kw = {}
        if getattr(args, "registry_url", None):
            search_kw["registry_url"] = args.registry_url
        if getattr(args, "public_key", None):
            search_kw["public_key_hex"] = args.public_key
        hits, down = _addons.search(query, **search_kw)
        if getattr(args, "json_output", False):
            print(json.dumps({"query": query, "count": len(hits),
                              "packs": [a.to_dict() for a in hits],
                              "unavailable": down}, indent=2))
            return 0
        for kind, why in down.items():
            print(f"  ({kind} unavailable: {why})")
        if not hits:
            print(f"No packs matching '{query}'")
            return 0
        print(f"{'Kind':<11} {'Pack':<25} {'Version':<10} {'Trust':<10} {'Status'}")
        print("-" * 72)
        for a in hits:
            status = "installed" if a.installed else "available"
            print(f"{a.kind:<11} {a.id:<25} {a.version or '?':<10} {a.trust:<10} {status}")
        print(f"\n{len(hits)} pack(s) matching '{query}'. Install: adk pack install <id>")
        return 0

    if sub == "sync":
        # License-driven convergence: install every entitled pack not present.
        # Delegates to the shared PacksPlugin sync (download → verify → extract).
        try:
            from adk.shell.plugins.builtins.packs import PacksPlugin
        except Exception as e:  # noqa: BLE001
            print(f"pack sync unavailable: {e}")
            return 1
        plugin = PacksPlugin()
        # Customer node talks to its portal/gateway; the v1 routes live there.
        portal = (
            os.environ.get("AITHER_PORTAL_URL")
            or os.environ.get("AITHER_ELYSIUM_URL")
            or genesis_url
            or "https://api.aitherium.com"
        ).rstrip("/")
        plugin._base_url = portal
        cfg = load_saved_config()
        token = cfg.get("api_key") or cfg.get("access_token") or os.environ.get("AITHER_API_KEY", "")
        if token:
            plugin.auth.set_auth(token, cfg.get("tenant_id"))
        sync_args = ["--dry-run"] if getattr(args, "dry_run", False) else []
        print(plugin._sync(sync_args))
        return 0

    if sub in ("buy", "negotiate"):
        import httpx as _httpx
        portal = (
            os.environ.get("AITHER_PORTAL_URL")
            or os.environ.get("AITHER_ELYSIUM_URL")
            or genesis_url
            or "https://api.aitherium.com"
        ).rstrip("/")
        cfg = load_saved_config()
        token = cfg.get("api_key") or cfg.get("access_token") or os.environ.get("AITHER_API_KEY", "")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
            headers["X-Aither-Api-Key"] = token
        try:
            if sub == "negotiate":
                body = {"listing_id": args.pack_id, "offer_credits": int(args.offer),
                        "rationale": getattr(args, "why", "")}
                with _httpx.Client(timeout=30.0, verify=tls_verify()) as c:
                    r = c.post(f"{portal}/v1/marketplace/negotiate", json=body, headers=headers)
                data = r.json() if r.content else {}
                print(json.dumps(data, indent=2))
                if data.get("decision") == "accept" and data.get("negotiation_token"):
                    print(f"\nAccepted at {data.get('agreed_credits')} credits. Buy it with:")
                    print(f"  adk pack buy {args.pack_id} --token {data['negotiation_token']} --install")
                return 0
            # buy
            body = {"listing_id": args.pack_id}
            if getattr(args, "token", ""):
                body["negotiation_token"] = args.token
            with _httpx.Client(timeout=60.0, verify=tls_verify()) as c:
                r = c.post(f"{portal}/v1/marketplace/purchase", json=body, headers=headers)
            data = r.json() if r.content else {}
            print(json.dumps(data, indent=2))
            if r.status_code == 200 and data.get("ok") and getattr(args, "install", False):
                from adk.shell.plugins.builtins.packs import PacksPlugin
                p = PacksPlugin()
                p._base_url = portal
                if token:
                    p.auth.set_auth(token, cfg.get("tenant_id"))
                print("\n" + p._sync([]))
            return 0 if r.status_code == 200 else 1
        except Exception as e:  # noqa: BLE001
            print(f"ERROR: {type(e).__name__}: {e}")
            return 1

    if sub in ("enable", "disable"):
        return _cmd_pack_enable(args.pack_id, enable=(sub == "enable"),
                                 allow_community=bool(getattr(args, "allow_community", False)))

    if sub == "install":
        pack_id = args.pack_id

        # A bundle on disk (`adk pack build` output): no Genesis, same verification gates.
        from adk.pack_author import install_local, is_local_bundle
        if is_local_bundle(pack_id):
            try:
                target = install_local(pack_id)
            except (OSError, ValueError) as exc:
                print(f"install failed: {exc}")
                return 1
            _record_pack_lock(target.name, version="local",
                              source=f"file:{Path(pack_id).name}",
                              sha256=_local_marker_sha(target), trust="local",
                              hash_of="tarball", dest=str(target))
            print(f"Pack installed from {Path(pack_id).name} to {target}")
            print("Restart `adk mcp serve` to load new tools.")
            return 0

        from adk.remote_pack_registry import is_remote_slug
        if is_remote_slug(pack_id):
            from adk import addons as _addons
            return _print_addon_result(
                _addons.install(
                    pack_id,
                    replace=bool(getattr(args, "replace", False)),
                    allow_community=bool(getattr(args, "allow_community", False)),
                    registry_url=getattr(args, "registry_url", None),
                    public_key_hex=getattr(args, "public_key", None),
                    dest_dir=getattr(args, "dest", None),
                ),
                as_json=bool(getattr(args, "json_output", False)),
            )

        if not getattr(args, "library_only", False):
            # One resolver for every surface: awpack -> Library -> awnode ext (adk.addons).
            return _print_addon_result(_addons_install(
                pack_id, replace=bool(getattr(args, "replace", False)),
                allow_community=bool(getattr(args, "allow_community", False))),
                as_json=bool(getattr(args, "json_output", False)))

        if pack_id.startswith("community:"):
            return _cmd_pack_install_community(pack_id[len("community:"):], genesis_url)

        # Deploy-based packs (grid, sovereign) — redirect to deploy command
        deploy_packs = {
            "grid-distributed": ("grid", "adk deploy grid"),
            "grid": ("grid", "adk deploy grid"),
        }
        if pack_id in deploy_packs:
            component, hint = deploy_packs[pack_id]
            print(f"\n  {pack_id} is an infrastructure pack — installing via deploy.\n")
            print(f"  Running: {hint}")
            print()
            # Delegate to deploy
            args.component = component
            args.dry_run = getattr(args, "dry_run", False)
            from adk.deploy import cmd_deploy_component
            return cmd_deploy_component(args)

        import httpx
        import hashlib
        import tarfile
        import shutil
        from io import BytesIO

        packs_dir = Path.home() / ".aitheros" / "packs"
        target = packs_dir / pack_id

        try:
            # Genesis checks the pack licence against the CALLER (_verify_pack_license),
            # so an unauthenticated download fails for every licensed pack. Every
            # candidate base is asked with the saved bearer (adk.pack_remote): an
            # override that names a host without the pack routes falls through to
            # the portal bridge instead of reading as "not found".
            from adk import pack_remote
            resp, used_base, tried = pack_remote.download(pack_id, genesis_url)
            if resp is None:
                print(f"Cannot reach the pack catalogue for '{pack_id}'. Tried:")
                for line in tried:
                    print(f"  {line}")
                print("Set AITHER_GENESIS_URL to a Genesis base, or check the network.")
                return 1
            genesis_url = used_base or genesis_url

            if resp.status_code == 401:
                print(f"Not signed in: the catalogue at {used_base} needs your account "
                      "to deliver a pack. Run `adk login`, then install again.")
                return 2

            if resp.status_code == 403:
                print(f"'{pack_id}' needs a license this account does not hold.")
                print(f"  Buy it:      adk pack buy {pack_id} --install")
                print("  Free packs:  adk pack list   (Tier column)")
                return 2

            if resp.status_code == 402:
                detail = resp.json().get("detail", "License required")
                if isinstance(detail, dict):
                    detail = detail.get("message", "License required")
                print(f"License required: {detail}")
                print("Purchase at: https://api.aitherium.com/marketplace")
                return 2

            if resp.status_code == 404:
                print(f"Pack '{pack_id}' not found at {used_base}")
                return 1

            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            print(f"Download failed: {e}")
            return 1
        except Exception as e:
            print(f"Cannot reach Genesis at {genesis_url}: {e}")
            return 1

        # Verify SHA
        expected_sha = resp.headers.get("X-Pack-SHA256", "")
        actual_sha = hashlib.sha256(resp.content).hexdigest()
        if expected_sha and actual_sha != expected_sha:
            print(f"SHA256 mismatch: expected {expected_sha[:16]}..., got {actual_sha[:16]}...")
            return 1

        # Ed25519 signature, the same check `adk pack sync` runs. A signature that is
        # present and wrong is always refused; an absent one follows the verifier's
        # policy (AITHER_PACK_REQUIRE_SIGNING, else required when a key is pinned).
        try:
            from adk.pack_verifier import verify_pack_tarball
        except ImportError:
            verify_pack_tarball = None
        if verify_pack_tarball is not None:
            verified, vmsg = verify_pack_tarball(
                resp.content, resp.headers.get("X-Aither-Pack-Signature"))
            if not verified:
                print(f"Signature check failed for '{pack_id}': {vmsg}")
                return 1

        # Extract
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)

        buf = BytesIO(resp.content)
        with tarfile.open(fileobj=buf, mode="r:gz") as tar:
            for member in tar.getmembers():
                if member.name.startswith("/") or ".." in member.name:
                    print(f"Unsafe path in archive: {member.name}")
                    return 1
            tar.extractall(target, filter="data")
        # Genesis nests every member under `<pack>-<version>/`; the loader reads
        # `<pack>/.toolpack.yaml` one level down, so flatten what was extracted.
        pack_remote.hoist_single_root(target)

        version = resp.headers.get("X-Pack-Version", "unknown")
        _record_pack_lock(pack_id, version=version, source=f"genesis:{genesis_url}",
                          sha256=actual_sha, trust="official", hash_of="tarball",
                          signature=("verified" if resp.headers.get("X-Aither-Pack-Signature")
                                     else "absent"),
                          dest=str(target))

        # Trigger MCP reload so new tools appear without manual restart
        mcp_reloaded = False
        try:
            httpx.post(f"{genesis_url}/mcp/reload", timeout=5)
            mcp_reloaded = True
        except Exception:
            pass  # Non-fatal — user can restart manually

        print(f"Pack '{pack_id}' v{version} installed to {target}")
        if mcp_reloaded:
            print("MCP tools reloaded — new tools are available now.")
        else:
            print("Restart `adk mcp serve` to activate.")

        # Auto-register with portal if pack has agent.yaml
        agent_yaml = target / pack_id / "agent.yaml"
        if not agent_yaml.exists():
            agent_yaml = target / "agent.yaml"
        if agent_yaml.exists():
            try:
                import yaml
                spec = yaml.safe_load(agent_yaml.read_text(encoding="utf-8")) or {}
                if spec.get("portal"):
                    import asyncio
                    from adk.registration import register_with_portal
                    success = asyncio.run(register_with_portal(spec))
                    if success:
                        print(f"Registered '{spec.get('name', pack_id)}' with portal.")
                    else:
                        print("Portal registration skipped (portal unreachable).")
            except Exception as e:
                print(f"Portal registration skipped: {e}")

        return 0

    if sub == "remove" and not getattr(args, "library_only", False):
        from adk import addons as _addons
        return _print_addon_result(_addons.remove(args.pack_id),
                                   as_json=bool(getattr(args, "json_output", False)))

    if sub == "remove":
        import shutil
        target = Path.home() / ".aitheros" / "packs" / args.pack_id
        if not target.is_dir():
            print(f"Pack '{args.pack_id}' is not installed")
            return 1
        shutil.rmtree(target)
        from adk.addon_lock import forget_install
        forget_install("library", args.pack_id)

        # Trigger MCP reload so removed tools disappear without manual restart
        mcp_reloaded = False
        try:
            import httpx
            httpx.post(f"{genesis_url}/mcp/reload", timeout=5)
            mcp_reloaded = True
        except Exception:
            pass  # Non-fatal — user can restart manually

        if mcp_reloaded:
            print(f"Pack '{args.pack_id}' removed. MCP tools reloaded.")
        else:
            print(f"Pack '{args.pack_id}' removed. Restart `adk mcp serve` to take effect.")
        return 0

    if sub == "info":
        import httpx
        pack_id = args.pack_id
        data = None
        why = ""
        from adk import pack_remote
        for base in pack_remote.bases(genesis_url):
            try:
                with httpx.Client(base_url=base, timeout=10,
                                  headers=pack_remote.auth_headers()) as c:
                    # Try new catalog API first
                    resp = c.get(f"/api/v1/catalog/packs/{pack_id}")
                    if resp.status_code == 404:
                        # Fallback to old API
                        resp = c.get(f"/v1/packs/{pack_id}/manifest")
                    if resp.status_code == 200:
                        data = resp.json()
                        # New API wraps in {"pack": {...}}
                        if isinstance(data, dict) and "pack" in data:
                            data = data["pack"]
                        break
                    why = f"HTTP {resp.status_code} from {base}"
            except Exception as e:  # noqa: BLE001 - fall back exactly like `pack list`
                why = f"{type(e).__name__}: {e}"
        if not isinstance(data, dict):
            # The per-pack route 401s for an anonymous caller while the list route does
            # not; `pack list`/`search` fall back, so `info` must too.
            data = _pack_info_offline(pack_id, genesis_url)
            if data is None:
                print(f"Pack '{pack_id}' not found" + (f" (catalog: {why})" if why else ""))
                return 1
        from adk.addon_lock import lookup as _lock_lookup
        lock_row = _lock_lookup(pack_id)

        print(f"Pack:        {data.get('name', pack_id)}")
        print(f"ID:          {data.get('id', pack_id)}")
        print(f"Version:     {data.get('version', '?')}")
        print(f"Type:        {data.get('type', '?')}")
        print(f"Tier:        {data.get('tier', 'free')}")
        print(f"Category:    {data.get('category', '?')}")
        print(f"Description: {data.get('description', '')}")
        if lock_row:
            print(f"Installed:   v{lock_row.get('version')} ({lock_row.get('trust')}) from "
                  f"{lock_row.get('source')}, sha256 {str(lock_row.get('sha256'))[:16]}..., "
                  f"signature {lock_row.get('signature')}")

        price = data.get("price_monthly_usd")
        if price is None:
            print("Price:       included in tier")
        elif price == 0:
            print("Price:       free")
        else:
            print(f"Price:       ${price}/mo add-on")

        deps = data.get("depends_on", [])
        if deps:
            print(f"Depends on:  {', '.join(deps)}")

        includes = data.get("includes", [])
        if includes:
            print(f"Includes:    {', '.join(includes)}")

        agents = data.get("agents", [])
        if agents:
            print(f"\nAgents ({len(agents)}):")
            for a in agents:
                identity = a.get("identity", "?").replace(".yaml", "")
                print(f"  - {identity} (effort cap: {a.get('effort_cap', '?')})")

        skills = data.get("skills", [])
        if skills:
            print(f"Skills:      {', '.join(skills)}")

        mcp_modules = data.get("mcp_modules", [])
        if mcp_modules:
            print(f"\nMCP Modules ({len(mcp_modules)}):")
            for m in mcp_modules:
                print(f"  - {m}")

        tool_count = data.get("tool_count")
        if tool_count:
            print(f"Tool count:  {tool_count}")

        skill_files = data.get("skill_files", [])
        if skill_files:
            print(f"\nSkill Files ({len(skill_files)}):")
            for sf in skill_files:
                print(f"  - {sf}")

        services = data.get("services", [])
        if services:
            print(f"\nServices ({len(services)}):")
            for s in services:
                print(f"  - {s.get('addon_id', '?')} (port {s.get('port', '?')})")

        # Fetch dependency tree
        try:
            with httpx.Client(base_url=genesis_url, timeout=10) as c:
                deps_resp = c.get(f"/api/v1/catalog/packs/{pack_id}/deps")
                if deps_resp.status_code == 200:
                    deps_data = deps_resp.json()
                    order = deps_data.get("install_order", [])
                    if len(order) > 1:
                        print(f"\nInstall order: {' -> '.join(order)}")
        except Exception:
            pass

        return 0

    if sub == "update":
        import httpx
        pack_id = getattr(args, "pack_id", None)
        packs_dir = Path.home() / ".aitheros" / "packs"

        if pack_id:
            # Update specific pack (any kind the add-on lock knows, else a Library dir)
            from adk.addon_lock import lookup as _lk
            target = packs_dir / pack_id
            if _lk(pack_id) is None and not target.is_dir():
                print(f"Pack '{pack_id}' is not installed")
                return 1
            print(f"Updating {pack_id}...")
            return _print_addon_result(_addons_install(pack_id, replace=True))
        else:
            # Update all installed packs
            if not packs_dir.is_dir():
                print("No packs installed")
                return 0
            installed = [
                d.name for d in packs_dir.iterdir()
                if d.is_dir() and (d / ".toolpack.yaml").exists()
            ]
            if not installed:
                print("No packs installed")
                return 0
            print(f"Updating {len(installed)} pack(s)...")
            from adk.addon_lock import installs as _all_installs
            refs = [f"{r['kind']}:{r['id']}" if r["kind"] != "library" else r["id"]
                    for r in _all_installs() if r.get("kind") != "skill"]
            refs += [pid for pid in installed if pid not in refs]
            failed = 0
            for ref in refs:
                print(f"  Updating {ref}...")
                failed += 1 if _print_addon_result(_addons_install(ref, replace=True)) else 0
            print("All packs updated." if not failed else f"{failed} update(s) failed.")
            return 1 if failed else 0

    if sub == "export":
        pack_ids = getattr(args, "pack_ids", "").split(",")
        output = getattr(args, "output", ".")
        if not pack_ids or not pack_ids[0]:
            print("Usage: adk pack export <pack-ids> [-o output_dir]")
            return 1

        import httpx
        try:
            with httpx.Client(base_url=genesis_url, timeout=30) as c:
                resp = c.post("/api/v1/catalog/resolve", json={"packs": pack_ids})
                if resp.status_code != 200:
                    print(f"Failed to resolve packs: {resp.text}")
                    return 1
                resolved = resp.json()
        except Exception as e:
            print(f"Cannot reach Genesis: {e}")
            return 1

        order = resolved.get("install_order", [])
        print(f"Resolved {len(order)} packs: {', '.join(order)}")
        print(f"Export to: {output}")
        print("(Offline export bundles are an enterprise feature — contact sales@aitherium.com)")
        return 0

    if sub == "customize":
        import yaml
        from adk.pack_discovery import load_agent_spec

        pack_name = args.pack_id
        pack_dir = Path.home() / ".aither" / "agents" / pack_name

        if not pack_dir.exists():
            print(f"ERROR: Pack '{pack_name}' not installed.")
            print(f"Install it with: adk install pack:{pack_name}")
            return 1

        # Parse options
        system_prompt = None
        capabilities = None
        show_spec = getattr(args, "show", False)

        if getattr(args, "system_prompt_file", None):
            try:
                sp = Path(getattr(args, "system_prompt_file")).expanduser()
                system_prompt = sp.read_text(encoding="utf-8")
            except Exception as e:
                print(f"ERROR: Failed to read system prompt file: {e}")
                return 1

        if getattr(args, "system_prompt", None):
            system_prompt = args.system_prompt

        if getattr(args, "capabilities", None):
            capabilities = [c.strip() for c in args.capabilities.split(",")]

        # If --show and no overrides, just display current spec
        if show_spec and not system_prompt and not capabilities:
            spec = load_agent_spec(pack_dir / "agent.yaml")
            if not spec:
                print("No agent.yaml found in pack")
                return 1
            print(f"Pack '{pack_name}' current spec:")
            print()
            for key, value in sorted(spec.items()):
                if isinstance(value, (list, tuple)):
                    val_str = "[" + ", ".join(str(v) for v in value) + "]"
                elif isinstance(value, dict):
                    val_str = "{...}"
                elif isinstance(value, str) and len(value) > 80:
                    val_str = value[:80] + "..."
                else:
                    val_str = str(value)
                print(f"  {key}: {val_str}")
            return 0

        # Build overlay
        if not system_prompt and not capabilities:
            print("ERROR: No options provided. Use --system-prompt, --system-prompt-file, --capabilities, or --show")
            return 1

        overlay = {}
        if system_prompt:
            if len(system_prompt) > 8000:
                print("ERROR: system_prompt exceeds 8000 character limit")
                return 1
            overlay["system_prompt"] = system_prompt

        if capabilities:
            overlay["capabilities"] = capabilities

        # Write agent.yaml.local
        local_yaml = pack_dir / "agent.yaml.local"
        try:
            local_yaml.write_text(yaml.dump(overlay, default_flow_style=False), encoding="utf-8")
        except Exception as e:
            print(f"ERROR: Failed to write agent.yaml.local: {e}")
            return 1

        # Show confirmation
        print(f"✓ Customized pack '{pack_name}'")
        print()
        print(f"Overrides saved to: {local_yaml}")
        print()
        if system_prompt:
            prompt_preview = system_prompt[:100].replace("\n", " ")
            print(f"  system_prompt: {prompt_preview}...")
        if capabilities:
            print(f"  capabilities: {', '.join(capabilities)}")
        print()
        print(f"Apply with: adk run --agents {pack_name}")
        return 0

    if sub == "import":
        # Import an external agent (e.g., Eve) to an AitherADK pack
        from adk.importers.eve import import_eve_agent

        agent_path = getattr(args, "agent_path", None)
        if not agent_path:
            print("Usage: adk pack import <eve_agent_path>")
            print()
            print("Converts an Eve agent to an AitherADK pack.")
            print()
            print("Example:")
            print("  adk pack import ./my-eve-agent")
            print()
            print("Requirements:")
            print("  - Eve agent must have a .compiled-manifest.json")
            print("  - Compiled manifest version must be 35")
            return 1

        try:
            result = import_eve_agent(agent_path)
            pack_id = result["pack_id"]
            pack_dir = result["pack_dir"]
            status = result["status"]

            print("✓ Eve agent imported to AitherADK pack!")
            print()
            print(f"  Pack ID:  {pack_id}")
            print(f"  Location: {pack_dir}")
            print(f"  Status:   {status}")
            print()
            print("Next steps:")
            print(f"  adk pack info {pack_id}")
            print(f"  adk pack install {pack_id}")
            return 0

        except FileNotFoundError as e:
            print(f"Error: {e}")
            return 1
        except ValueError as e:
            print(f"Error: {e}")
            return 1
        except Exception as e:  # noqa: BLE001
            print(f"Import failed: {type(e).__name__}: {e}")
            return 1

    print("Usage: adk pack [list|search|install|remove|info|update|export|customize|import]")
    return 1


def _cmd_skills(args) -> int:
    """Handle `adk skills` subcommands."""
    import json as _json

    sub = getattr(args, "skills_command", None)
    try:
        from adk.skills import SkillStore
    except ImportError:
        print("Skills module not available.")
        return 1

    store = SkillStore()

    from adk import addons as _addons
    from adk.addon_lock import installs as _installs

    if sub in ("install", "update", "remove"):
        target = getattr(args, "target", "claude")
        if sub == "remove":
            res = _addons.remove_skill(args.name)
        elif _addons.is_remote_skill(args.name):
            res = _addons.install_remote_skill(
                args.name, target=target, replace=(sub == "update"),
                allow_community=bool(getattr(args, "allow_community", False)))
        else:
            from adk.addon_lock import lookup as _lk
            row = _lk(args.name, "skill") if sub == "update" else None
            for _tname, _root in (_addons.skill_targets().items() if row else ()):
                if Path(str(row.get("dest", ""))).parent.parent == _root:
                    target = _tname  # update in place, wherever it was installed
            if row and _addons.is_remote_skill(str(row.get("source", ""))):
                # Updating a third-party skill re-fetches the SAME source it was approved
                # from; a different source is a new install and asks again.
                res = _addons.install_remote_skill(str(row["source"]), target=target,
                                                   replace=True, allow_community=True)
            else:
                res = _addons.install_skill(args.name, target=target,
                                            replace=(sub == "update"))
        return _print_addon_result(res, as_json=bool(getattr(args, "json_output", False)))

    if sub == "list" or sub is None:
        skills = store.list_all()
        installed = _installs("skill")
        print("Learned skills (saved from past runs):")
        if not skills:
            print("  none yet")
        for s in skills:
            tags = ", ".join(s.tags[:3]) if s.tags else ""
            print(f"  {s.name:<30} {s.success_count:<8} {tags}")
        print("\nInstalled skills (adk skills install):")
        if not installed:
            print("  none -- find one with `adk skills search <query>`")
        for r in installed:
            print(f"  {r['id']:<30} {r.get('dest', '')}")
        return 0

    if sub == "search":
        results = store.search(args.query)
        shelf, down = _addons.search(args.query, kinds=("skill",))
        if getattr(args, "json_output", False):
            print(_json.dumps({"query": args.query,
                               "learned": [{"name": s.name, "description": s.description}
                                           for s in results],
                               "installable": [a.to_dict() for a in shelf],
                               "unavailable": down}, indent=2))
            return 0
        if not results and not shelf:
            print(f"No skills matching '{args.query}'")
            for kind, why in down.items():
                print(f"  ({kind} unavailable: {why})")
            return 0
        for s in results:
            print(f"  learned  {s.name}: {s.description}")
        for a in shelf:
            mark = "installed" if a.installed else "install: adk skills install " + a.id
            print(f"  awskills {a.id}: {a.summary[:70]}  [{mark}]")
        return 0

    if sub == "export":
        data = store.export_agentskills()
        print(_json.dumps(data, indent=2))
        return 0

    print("Usage: adk skills [list|search|export]")
    return 1


def _cmd_listen(args) -> int:
    """Handle `adk listen` subcommands — real-time audio intelligence."""
    sub = getattr(args, "listen_command", None)

    genesis_url = os.environ.get("AITHER_GENESIS_URL",
                                  os.environ.get("AITHER_URL", "http://localhost:8001"))

    if sub in ("audiobook", "meeting", "note"):
        try:
            import httpx
        except ImportError:
            print("httpx required: pip install httpx")
            return 1

        if sub == "audiobook":
            body = {
                "mode": "audiobook",
                "book_title": getattr(args, "title", ""),
                "author": getattr(args, "author", ""),
                "genre": getattr(args, "genre", "litrpg"),
                "capture_backend": getattr(args, "backend", "wasapi"),
                "audio_source": getattr(args, "audio_file", None),
                "workspace_id": getattr(args, "workspace", None),
            }
        elif sub == "meeting":
            mt = getattr(args, "meeting_type", "meeting")
            body = {
                "mode": "lecture" if mt == "lecture" else "meeting",
                "meeting_title": getattr(args, "title", ""),
                "meeting_type": mt,
                "participants": getattr(args, "participants", []),
                "capture_backend": getattr(args, "backend", "wasapi"),
                "workspace_id": getattr(args, "workspace", None),
            }
        else:  # note
            body = {
                "mode": "voice_note",
                "meeting_title": getattr(args, "title", "Voice Note"),
                "capture_backend": getattr(args, "backend", "wasapi"),
                "workspace_id": getattr(args, "workspace", None),
            }

        with httpx.Client(base_url=genesis_url, timeout=30) as c:
            resp = c.post("/audiobook/start", json=body)
            if resp.status_code != 200:
                print(f"Error: {resp.text}")
                return 1
            data = resp.json()

        sid = data.get("session_id", "")
        mode_label = {"audiobook": "Audiobook companion",
                      "meeting": "Meeting transcription",
                      "note": "Voice note"}[sub]
        print(f"{mode_label} started: {sid[:12]}")
        print(f"  Stop:   adk listen stop {sid[:12]}")
        print(f"  Export: adk listen export {sid[:12]}")
        return 0

    elif sub == "sessions":
        import httpx
        with httpx.Client(base_url=genesis_url, timeout=10) as c:
            resp = c.get("/audiobook/sessions")
            if resp.status_code != 200:
                print(f"Error: {resp.text}")
                return 1
            sessions = resp.json().get("sessions", [])

        if not sessions:
            print("No active sessions.")
        for s in sessions:
            sid = s.get("session_id", "")[:12]
            title = s.get("book_title", "Untitled")
            chunks = s.get("chunks_processed", 0)
            print(f"  {sid}  {title:<30}  {chunks} chunks")
        return 0

    elif sub == "stop":
        import httpx
        session_id = args.session_id
        # Partial ID matching
        if len(session_id) < 36:
            with httpx.Client(base_url=genesis_url, timeout=10) as c:
                resp = c.get("/audiobook/sessions")
                if resp.status_code == 200:
                    sessions = resp.json().get("sessions", [])
                    matches = [s for s in sessions
                               if s["session_id"].startswith(session_id)]
                    if len(matches) == 1:
                        session_id = matches[0]["session_id"]
                    elif len(matches) > 1:
                        print(f"Ambiguous ID '{session_id}' — {len(matches)} matches.")
                        return 1

        with httpx.Client(base_url=genesis_url, timeout=15) as c:
            resp = c.post(f"/audiobook/{session_id}/stop")
            if resp.status_code != 200:
                print(f"Error: {resp.text}")
                return 1
        print(f"Session stopped: {session_id[:12]}")
        return 0

    elif sub == "export":
        import httpx
        session_id = args.session_id
        fmt = getattr(args, "fmt", "notes")
        output = getattr(args, "output", None)

        with httpx.Client(base_url=genesis_url, timeout=15) as c:
            resp = c.get(f"/audiobook/{session_id}/export/{fmt}")
            if resp.status_code != 200:
                print(f"Error: {resp.text}")
                return 1
            data = resp.json()

        content = data.get("content") or data.get("transcript", "")
        if output:
            with open(output, "w", encoding="utf-8") as f:
                f.write(content)
            print(f"Exported to {output}")
        else:
            print(content)
        return 0

    print("Usage: adk listen [audiobook|meeting|note|sessions|stop|export]")
    return 1


def _cmd_soul(args) -> int:
    """Handle `adk soul` subcommands."""
    sub = getattr(args, "soul_command", None)

    if sub == "import":
        from pathlib import Path
        from adk.identity import load_soul_md, Identity

        path = Path(args.path)
        if not path.exists():
            print(f"File not found: {path}")
            return 1

        config = load_soul_md(path)
        identity = Identity(**{k: v for k, v in config.items() if k != "knowledge"})
        print(f"Imported identity: {identity.name}")
        if identity.description:
            print(f"  Description: {identity.description}")
        if identity.skills:
            print(f"  Skills: {', '.join(identity.skills)}")
        if config.get("knowledge"):
            print(f"  Knowledge: {len(config['knowledge'])} chars")

        # Save as YAML
        import yaml
        out_path = Path("identities") / f"{identity.name}.yaml"
        out_path.parent.mkdir(exist_ok=True)
        data = {
            "name": identity.name,
            "role": identity.role,
            "description": identity.description,
            "skills": identity.skills,
        }
        if identity.system_prompt:
            data["system_prompt"] = identity.system_prompt
        out_path.write_text(yaml.dump(data, default_flow_style=False), encoding="utf-8")
        print(f"  Saved to: {out_path}")
        return 0

    if sub == "export":
        from adk.identity import load_identity, export_soul_md

        identity = load_identity(args.name)
        print(export_soul_md(identity))
        return 0

    print("Usage: adk soul [import|export]")
    return 1


# ---------------------------------------------------------------------------
# adk train — training pipeline management
# ---------------------------------------------------------------------------

def _community_headers() -> dict:
    """Auth for the community plane: the account's own key, nothing else."""
    cfg = load_saved_config()
    api_key = cfg.get("api_key") or os.environ.get("AITHER_API_KEY", "")
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _cmd_pack_publish(args, genesis_url: str) -> int:
    """`adk pack publish <dir>`: build -> community submit -> bundle upload.

    With ``--registry-out DIR``, packages and ``awseal``-signs the pack directly
    into a static/API Pack Registry directory (``registry.json`` + ``bundles/``).

    Exit 0 only when the listing exists AND its bundle uploaded; any non-2xx is 1.
    """
    registry_out = getattr(args, "registry_out", None)
    if registry_out:
        from adk.remote_pack_registry import RegistryError, publish_pack_to_registry

        try:
            entry = publish_pack_to_registry(
                args.pack_dir,
                registry_out,
                org=getattr(args, "org", None) or "aitherium",
                base_url=getattr(args, "base_url", None)
                or "https://developer.aitherium.com/api/packs/bundles",
                key_path=getattr(args, "key", None),
            )
        except RegistryError as exc:
            print(f"NOT published [{exc.code}]: {exc.message}")
            return 1
        print(
            f"published {entry['slug']} v{entry['version']} -> {Path(registry_out) / 'registry.json'} "
            f"(sha256 {entry['sha256'][:16]}..., awseal signed)"
        )
        print(f"Install anywhere with: adk pack install {entry['slug']}")
        return 0

    from adk import pack_author
    from adk.community_publish import CommunityError, publish_bundle

    headers = _community_headers()
    if not headers and not getattr(args, "dry_run", False):
        print("Not signed in: run `adk register` / set AITHER_API_KEY first.")
        return 1
    try:
        built = pack_author.build(args.pack_dir, getattr(args, "output", None))
    except ValueError as exc:
        print(f"error: {exc}")
        return 1
    rep = pack_author.validate(args.pack_dir)
    manifest = rep.manifest or {}
    pid = str(manifest.get("id") or Path(args.pack_dir).name)
    name = str(manifest.get("name") or pid)
    summary = (getattr(args, "summary", None) or str(manifest.get("description") or "")
               or f"Tool pack {pid}").strip()[:300]
    print(f"built {built.tarball} ({built.files} files, sha256 {built.sha256})")
    if getattr(args, "dry_run", False):
        print("dry run: nothing submitted")
        return 0
    try:
        import httpx

        with httpx.Client(timeout=120.0) as client:
            res = publish_bundle(
                client, genesis_url, headers,
                bundle=built.tarball, kind=getattr(args, "kind", None) or "tool",
                name=name, summary=summary,
                description=str(manifest.get("description") or ""),
                version=str(manifest.get("version") or "0.1.0"),
                one_time_cents=int(getattr(args, "one_time_cents", 0) or 0),
                subscription_cents=int(getattr(args, "subscription_cents", 0) or 0),
                tags=list(manifest.get("tags") or []),
            )
    except CommunityError as exc:
        print(f"NOT published: {exc.message}")
        if exc.status == 403:
            print("Publishing needs an approved publisher account "
                  "(POST /v1/marketplace/community/publisher/apply).")
        return 1
    except Exception as exc:  # noqa: BLE001 -- network, TLS, missing httpx
        print(f"NOT published: {exc}")
        return 1
    print(f"submitted listing {res.listing_id} (status {res.status}, scan {res.scan_decision}, "
          f"signed {'yes' if res.signed else 'no'})")
    print("A moderator reviews it before buyers can see it.")
    print(f"Buyers install it with: adk pack install community:{res.listing_id}")
    return 0


def _cmd_pack_install_community(listing_id: str, genesis_url: str) -> int:
    """`adk pack install community:<id>`: download (purchase-gated), verify, extract."""
    from adk.community_publish import CommunityError, download_listing, install_bundle

    if not listing_id:
        print("Usage: adk pack install community:<listing-id>")
        return 1
    try:
        import httpx

        with httpx.Client(timeout=120.0) as client:
            dl = download_listing(client, genesis_url, _community_headers(), listing_id)
        target = install_bundle(dl, listing_id, Path.home() / ".aitheros" / "packs")
    except CommunityError as exc:
        print(exc.message)
        if exc.status == 401:
            print("Sign in first: `adk register` or set AITHER_API_KEY.")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"install failed: {exc}")
        return 1
    _record_pack_lock(Path(target).name, version=dl.version or "unknown",
                      source=f"community:{listing_id}", sha256=dl.sha256, trust="community",
                      hash_of="tarball", signature="verified" if dl.signature else "absent",
                      dest=str(target))
    print(f"installed {listing_id} v{dl.version or '?'} to {target} "
          f"(sha256 {dl.sha256[:16]}..., signature {'verified' if dl.signature else 'absent'})")
    print("Restart `adk mcp serve` to load new tools.")
    return 0


def _get_genesis_url() -> str:
    """Resolve the training API URL — Genesis, ADK server, or Aitherium cloud.

    Priority:
    1. AITHER_GENESIS_URL env var (explicit Genesis)
    2. elysium_url from saved config (remote connected desktop)
    3. Local ADK server on configured port (if reachable)
    4. The portal's Genesis bridge (``adk.control_plane.genesis_data_base``)

    ``http://localhost:8001`` is never probed or returned: Genesis publishes no
    host port (it sits behind the fleet load balancer and speaks TLS), so that
    address answered nothing on an owner machine and nothing for an outside
    user. Measured 2026-11-12 it was still the final fallback here, which is why
    ``adk pack install`` said "Cannot reach Genesis" on a machine where the
    bridge answers.
    """
    import urllib.request
    import urllib.error

    cfg = load_saved_config()

    # Explicit env var
    explicit = os.environ.get("AITHER_GENESIS_URL", "")
    if explicit:
        return explicit.rstrip("/")

    # Remote connected instance
    elysium = cfg.get("elysium_url") or cfg.get("aither_gateway_url", "")
    if elysium:
        return elysium.rstrip("/")

    # Probe local ADK server
    server_port = cfg.get("server_port", 8080)
    try:
        req = urllib.request.Request(f"http://localhost:{server_port}/health")
        with urllib.request.urlopen(req, timeout=2) as resp:
            if resp.status == 200:
                return f"http://localhost:{server_port}"
    except (urllib.error.URLError, ConnectionError, OSError):
        pass

    # Cloud (no local Genesis): the portal's Genesis bridge. This used to return
    # gateway.aitherium.com, which is the MCP gateway -- it has none of the
    # training or pack routes, so every cloud `adk train` / `adk pack` call 404'd.
    # With or without a saved key: an anonymous caller gets the bridge's own
    # 401 ("run `adk login`"), which is a true statement, instead of a refused
    # connection to a port nothing listens on.
    from adk.control_plane import genesis_data_base
    return genesis_data_base()


def _train_headers() -> dict:
    """Build auth headers for Genesis training API calls."""
    cfg = load_saved_config()
    api_key = cfg.get("api_key") or os.environ.get("AITHER_API_KEY", "")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    tenant_id = cfg.get("tenant_id") or os.environ.get("AITHER_TENANT_ID", "")
    if tenant_id:
        headers["X-Tenant-ID"] = tenant_id
    return headers


def _cmd_train(args) -> int:
    import json as _json
    import urllib.request
    import urllib.error

    genesis = _get_genesis_url()
    headers = _train_headers()
    sub = getattr(args, "train_command", None)

    def _api(method: str, path: str, body: dict | None = None) -> dict:
        data = _json.dumps(body).encode() if body else None
        req = urllib.request.Request(
            f"{genesis}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return _json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                err = _json.loads(exc.read())
                detail = err.get("detail", str(exc))
            except Exception:
                detail = str(exc)
            print(f"  Error ({exc.code}): {detail}")
            return {"error": detail}
        except (urllib.error.URLError, OSError) as exc:
            print(f"  Cannot reach Genesis at {genesis}: {exc}")
            return {"error": str(exc)}

    if sub == "status":
        print(f"  Connecting to {genesis}...")
        dashboard = _api("GET", "/training/dashboard")
        if "error" in dashboard:
            return 1
        readiness = _api("GET", "/training/pipeline/readiness")

        print()
        print("  Training Dashboard")
        print(f"  {'='*40}")
        print(f"  Total Runs:     {dashboard.get('total_runs', 0)}")
        print(f"  Active Runs:    {dashboard.get('active_runs', 0)}")
        print(f"  Successful:     {dashboard.get('successful_runs', 0)}")
        print(f"  Failed:         {dashboard.get('failed_runs', 0)}")
        print(f"  Total Cost:     ${dashboard.get('total_cost_usd', 0):.2f}")
        print(f"  GPU Hours:      {dashboard.get('total_gpu_hours', 0):.1f}")
        print()
        ready = readiness.get("ready", False)
        count = readiness.get("count", 0)
        threshold = readiness.get("threshold", 50)
        status_icon = "READY" if ready else "NOT READY"
        print(f"  Corpus: {status_icon} ({count}/{threshold} examples)")
        return 0

    elif sub == "launch":
        body = {
            "model_preset": args.preset,
            "target_gpu": args.gpu,
            "epochs": args.epochs,
            "lora_r": args.lora_r,
            "max_gpu_price": args.max_price,
            "auto_benchmark": not args.no_benchmark,
            "auto_deploy": args.auto_deploy,
        }
        if args.dataset:
            body["dataset_url"] = args.dataset

        print(f"  Launching training: {args.preset} on {args.gpu}...")
        result = _api("POST", "/training/orchestrate", body)
        if "error" in result:
            return 1
        run_id = result.get("run_id", "???")
        print(f"  Training run started: {run_id}")
        print(f"  Monitor: adk train logs {run_id[:12]}")
        return 0

    elif sub == "logs":
        run_id = args.run_id
        result = _api("GET", f"/training/runs/{run_id}/logs?lines={args.lines}")
        if "error" in result:
            return 1
        logs = result.get("logs", result.get("stdout", ""))
        if logs:
            print(logs)
        else:
            print("  No logs available yet.")
        return 0

    elif sub == "cancel":
        run_id = args.run_id
        result = _api("POST", f"/training/runs/{run_id}/cancel")
        if "error" in result:
            return 1
        print(f"  Training run {run_id} cancelled.")
        return 0

    elif sub == "runs":
        result = _api("GET", "/training/runs")
        if "error" in result:
            return 1
        runs = result.get("runs", result) if isinstance(result, dict) else result
        if not isinstance(runs, list):
            runs = []
        if not runs:
            print("  No training runs found.")
            return 0

        status_filter = getattr(args, "status", None)
        if status_filter:
            runs = [r for r in runs if r.get("status") == status_filter]

        print()
        print(f"  {'RUN ID':<20} {'STATUS':<15} {'MODEL':<25} {'GPU':<15} {'COST':>8}")
        print(f"  {'-'*20} {'-'*15} {'-'*25} {'-'*15} {'-'*8}")
        for run in runs[:20]:
            rid = (run.get("run_id", "")[:18] or "???")
            status = run.get("status", "?")
            model = (run.get("model_preset", "?")[:23] or "?")
            gpu = (run.get("gpu_name", "") or run.get("target_gpu", "?"))[:13]
            cost = run.get("cost_usd", 0)
            print(f"  {rid:<20} {status:<15} {model:<25} {gpu:<15} ${cost:>7.2f}")
        return 0

    elif sub == "register-gpu":
        host = args.host
        port = args.port
        gpu_model = getattr(args, "gpu_model", None) or ""
        vram = getattr(args, "vram", None) or 0

        # Auto-detect GPU if not specified
        if not gpu_model or not vram:
            try:
                import torch
                if torch.cuda.is_available():
                    props = torch.cuda.get_device_properties(0)
                    if not gpu_model:
                        gpu_model = props.name
                    if not vram:
                        vram = props.total_mem // (1024 ** 3)
                    print(f"  Detected: {gpu_model} ({vram}GB)")
                else:
                    print("  Warning: No CUDA GPU detected locally.")
            except ImportError:
                print("  Warning: PyTorch not installed, cannot auto-detect GPU.")

        body = {
            "name": f"adk-{host}-gpu",
            "host": host,
            "port": port,
            "capabilities": ["training", "inference"],
            "gpu_model": gpu_model,
            "gpu_vram_gb": vram,
            "node_type": "gpu_node",
            "location": "workstation",
        }
        result = _api("POST", "/compute/nodes/register", body)
        if "error" in result:
            # Try gateway mesh as fallback
            result = _api("POST", "/gateway/nodes/register", body)
            if "error" in result:
                print("  Failed to register GPU node.")
                return 1

        node_id = result.get("node_id", result.get("id", ""))
        print(f"  GPU registered: {gpu_model} ({vram}GB) at {host}:{port}")
        if node_id:
            print(f"  Node ID: {node_id}")
        print("  This GPU is now available for training via 'adk train launch --gpu customer'")
        return 0

    else:
        print("Usage: adk train [status|launch|logs|cancel|runs|register-gpu]")
        print()
        print("  status         Check training readiness and dashboard stats")
        print("  launch         Launch a new training run")
        print("  logs <run_id>  Stream training logs")
        print("  cancel <id>    Cancel an active run")
        print("  runs           List recent training runs")
        print("  register-gpu   Register your local GPU for remote training")
        return 1


# ---------------------------------------------------------------------------
# Slash-command manifest — auto-generates from argparse for AitherShell
# ---------------------------------------------------------------------------

def build_command_manifest() -> list[dict]:
    """Return a structured manifest of all CLI commands for AitherShell slash-command auto-discovery.

    AitherShell queries GET /slash-commands on the ADK server, gets this manifest,
    and registers each command as a /name slash command with tab-completion.

    Returns list of: {name, help, args: [{name, flags, required, type, default, help, choices}], subcommands: [...]}
    """
    # Build a temporary parser just for introspection (never calls parse_args)
    p = argparse.ArgumentParser(prog="adk")
    sub = p.add_subparsers(dest="command")

    # Import and call the registration block — we'll inline a lightweight
    # version that just registers the parser structure, not the dispatch.
    # This avoids import-time side effects.
    _register_commands(sub)

    commands = []
    for action in p._subparsers._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, subparser in action.choices.items():
            cmd = {"name": name, "help": "", "args": [], "subcommands": []}
            for ca in action._choices_actions:
                if ca.dest == name:
                    cmd["help"] = ca.help or ""
                    break
            for act in subparser._actions:
                if isinstance(act, argparse._HelpAction):
                    continue
                if isinstance(act, argparse._SubParsersAction):
                    for sn, sp in act.choices.items():
                        sc = {"name": sn, "help": "", "args": []}
                        for sca in act._choices_actions:
                            if sca.dest == sn:
                                sc["help"] = sca.help or ""
                                break
                        for sa in sp._actions:
                            if isinstance(sa, (argparse._HelpAction, argparse._SubParsersAction)):
                                continue
                            ai = _extract_arg(sa)
                            sc["args"].append(ai)
                        cmd["subcommands"].append(sc)
                    continue
                cmd["args"].append(_extract_arg(act))
            commands.append(cmd)
    return commands


def _extract_arg(act) -> dict:
    """Extract argument info from an argparse action."""
    # required is computed, never read from argparse's attribute: 3.10 and
    # 3.12 DISAGREE on the value for nargs='*'/REMAINDER positionals (3.10
    # reports True, 3.12 False — measured 2026-08-28 on `image prompt`,
    # `decide_args`, `shell_args`, `platform_args`), so the doc generated
    # under one interpreter went STALE in CI under the other. A positional
    # is required only when nargs is absent (or a positive count); '*' '?'
    # and REMAINDER are all zero-or-more.
    ai = {
        "name": act.dest,
        "flags": act.option_strings or [],
        "required": (act.required if bool(act.option_strings)
                     else (act.nargs not in ("?", "*", argparse.REMAINDER))),
        "type": act.type.__name__ if act.type else "str",
        "default": act.default if act.default != argparse.SUPPRESS else None,
        "help": act.help or "",
    }
    if act.choices:
        ai["choices"] = list(act.choices)
    return ai


_CLI_HELP_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Quickstart & Coding", (
        "start", "init", "new", "run", "chat", "shell", "harness", "up", "down",
        "stack", "wizard", "setup", "setup-all", "quickstart", "quickstart-local",
        "onboard", "onboard-remote", "learn", "gobbonet", "solve", "fusion", "bonsai",
        "bonsai-local",
    )),
    ("Agents, Packs & Tools", (
        "agent", "agents", "bot", "invoke", "aeon", "create-app", "pack", "packs",
        "skills", "tools", "mcp", "acp", "addon", "component", "components",
        "install", "publish", "publish-preflight", "bricks", "connectors",
        "forge", "soul", "doc", "notebook", "briefs", "contribute",
    )),
    ("Harnesses, Decisions & Workflows", (
        "decide", "approvals", "claude", "claude-model", "claude-account",
        "antigravity", "agent-prompt", "sandbox", "workflow", "jobs", "cron",
        "eval", "test", "explore", "wm", "train", "baseline",
    )),
    ("Local Models, Memory & Knowledge", (
        "models", "backend", "awrouter", "router", "image", "voice", "memory", "kb", "embed",
        "ingest", "graph", "index", "patterns", "spec", "routing",
        "free-cloud", "gpu", "inference", "kvholder",
    )),
    ("Mesh, Grid & Sync", (
        "mesh", "grid", "pool", "join", "link", "pair", "pair-mode", "awconnect",
        "relay", "mail", "listen", "sync", "storage", "family-drive", "backup",
        "devices", "discover", "catalog", "lookout", "mothership", "mobile",
        "desk", "home", "ui", "workspace", "rc", "ssh", "ssh-cert", "fleet",
        "fleet-host", "instance", "volunteer", "intel", "ambient", "x-session",
    )),
    ("Auth, Security & Diagnostics", (
        "auth", "login", "logout", "register", "reregister", "whoami", "keys", "secret",
        "vault", "license", "balance", "wallet", "costs", "spend", "crypto",
        "tenant", "operator", "host", "admin", "status", "doctor", "upgrade",
        "autoupdate", "connect", "disconnect", "deploy", "gateway", "integrate",
        "feedback", "support", "platform",
    )),
)

_CLI_HELP_EPILOG = (
    "Disambiguation:\n"
    "  adk decide   Human Decision Cards (raise/list/answer structured asks)\n"
    "  awdecide     Automated Typed-Decision Ladder + Brier Ledger (separate brick)\n"
    "\n"
    "Run `adk <command> --help` for flags on any command."
)


class _GroupedArgumentParser(argparse.ArgumentParser):
    """Top-level ``adk`` parser that renders subcommands in topical groups
    while keeping 100% flat ``adk <command>`` dispatch unchanged."""

    def format_help(self) -> str:
        if self.prog != "adk":
            return super().format_help()
        sub_action = next(
            (a for a in self._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        if sub_action is None:
            return super().format_help()

        helps: dict[str, str] = {}
        order: list[str] = []
        for ca in getattr(sub_action, "_choices_actions", ()):
            name = str(ca.dest)
            helps[name] = str(ca.help or "")
            order.append(name)
        for name in getattr(sub_action, "choices", ()):
            if name not in helps:
                helps[name] = ""
                order.append(name)

        lines = [
            f"usage: {self.prog} [-h] [--version] [--self-test] <command> [args ...]",
            "",
        ]
        if self.description:
            lines.append(self.description)
            lines.append("")
        lines.append("options:")
        lines.append("  -h, --help                 show this help message and exit")
        lines.append("  --version                  show program's version number and exit")
        lines.append("  --self-test, --selftest    run offline CLI and package self-test")

        seen: set[str] = set()
        for group_title, cmds in _CLI_HELP_GROUPS:
            present = [c for c in cmds if c in helps and c not in seen]
            if not present:
                continue
            lines.append("")
            lines.append(f"{group_title}:")
            for cmd in present:
                seen.add(cmd)
                desc = helps[cmd]
                lines.append(f"  {cmd:<22} {desc}" if desc else f"  {cmd}")

        leftover = [c for c in order if c not in seen]
        if leftover:
            lines.append("")
            lines.append("Other Commands:")
            for cmd in leftover:
                desc = helps[cmd]
                lines.append(f"  {cmd:<22} {desc}" if desc else f"  {cmd}")

        lines.append("")
        lines.append(_CLI_HELP_EPILOG)
        lines.append("")
        return "\n".join(lines)


def _cli_self_test() -> int:
    """Offline CLI self-test: prove parser construction, grouped help, and passthrough verbs."""
    parser = get_parser()
    help_text = parser.format_help()
    if "Quickstart & Coding:" not in help_text or "awdecide" not in help_text:
        print("adk --self-test FAIL: grouped help or disambiguation missing", file=sys.stderr)
        return 1
    sub_action = next(
        (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
        None,
    )
    choices = set(getattr(sub_action, "choices", {}).keys())
    missing = [v for v in _PASSTHROUGH_VERBS if v not in choices]
    if missing:
        print(f"adk --self-test FAIL: unregistered passthrough verbs: {missing}", file=sys.stderr)
        return 1
    print(f"adk --self-test OK ({len(choices)} commands across {len(_CLI_HELP_GROUPS)} groups)")
    return 0


_cached_parser: argparse.ArgumentParser | None = None


def get_parser() -> argparse.ArgumentParser:
    """Return the full CLI parser (cached).

    The name and docstring promise a REAL parser, and an empty-returning
    helper is a trap: until 2026-08-31 this returned a bare ArgumentParser
    with NO subcommands, populated only as a side effect of main() running —
    so any caller that asked before main() got a parser that accepted
    nothing, and the failure read as "unrecognized arguments" (measured: a
    smoke test hit exactly that). No source caller exists today (the
    manifest builder and main() construct their own), but the function is
    part of the package surface, so it must do what its name says.
    """
    global _cached_parser
    if _cached_parser is None:
        _cached_parser = _GroupedArgumentParser(
            prog="adk",
            description="AitherADK — Build AI agent fleets with any LLM backend",
        )
        from adk import __version__ as _adk_version
        _cached_parser.add_argument("--version", action="version", version=f"adk {_adk_version}")
        _cached_parser.add_argument(
            "--self-test", "--selftest", dest="self_test", action="store_true",
            help="Run offline CLI and package self-test",
        )
        _register_commands(_cached_parser.add_subparsers(dest="command"))
    return _cached_parser


def _register_grid_parser(sub):
    """Register `adk grid ...` on *sub*. Shared by the CLI and the /grid shell
    plugin, which builds its own small parser so it never depends on the
    whole `adk` parser constructing cleanly."""
    grid_p = sub.add_parser(
        "grid", help="Manage grid distributed nodes (add, remove, list, test, sync)")
    grid_sub = grid_p.add_subparsers(dest="grid_command")
    grid_status_p = grid_sub.add_parser(
        "status", help="Show grid topology and health of all nodes")
    grid_status_p.add_argument("--all", action="store_true",
                               help="Show every node (default: top 5)")
    grid_add_p = grid_sub.add_parser("add", help="Add a node to the grid")
    grid_add_p.add_argument("role", choices=["reasoning", "cluster"], help="Node role")
    grid_add_p.add_argument("host", help="Hostname or IP address")
    grid_add_p.add_argument("--port", type=int, default=8121, help="llama.cpp port (default: 8121)")
    grid_add_p.add_argument("--model", help="Model name override")
    grid_rm_p = grid_sub.add_parser("remove", help="Remove a node from the grid")
    grid_rm_p.add_argument("host", help="Hostname or IP to remove")
    grid_test_p = grid_sub.add_parser("test", help="Test connectivity to all or specific nodes")
    grid_test_p.add_argument("host", nargs="?", help="Specific host to test (default: all)")
    grid_sub.add_parser(
        "sync", help="Sync grid config to your Aitherium workspace (requires login)")
    grid_sub.add_parser("pull", help="Pull grid config from your Aitherium workspace")
    # Mesh registry (the platform's enrolled nodes, via the AitherGateway tunnel)
    grid_enroll_p = grid_sub.add_parser(
        "enroll", help="Mint a single-use token to onboard a remote machine as a mesh node")
    grid_enroll_p.add_argument(
        "--ttl", type=float, default=1.0, help="Token lifetime in hours (default 1, max 24)")
    grid_enroll_p.add_argument("--tenant", default="", help="Attribute the node to a tenant slug")
    grid_enroll_p.add_argument("--label", default="", help="Human label for the node")
    grid_sub.add_parser("ls", help="List enrolled mesh nodes (GPU, memory, containers, status)")
    grid_act_p = grid_sub.add_parser("activate", help="Activate a Grid Pro/Enterprise license key")
    grid_act_p.add_argument(
        "license_key", help="License key from your purchase ('-' reads it from stdin)")
    grid_rm_mesh_p = grid_sub.add_parser(
        "deregister", help="Remove an enrolled mesh node from the registry")
    grid_rm_mesh_p.add_argument("node_id", help="Node id or name to deregister")
    # One-command pool join, step 1: probe this node and plan its pool role.
    grid_join_p = grid_sub.add_parser(
        "join",
        help="Plan this node's role in a pooled model (rpc-vram / rpc-cpu / kvholder / local); "
             "--register POOL_ID records it (starts nothing)")
    from adk.pool_role import add_arguments as _pool_role_args
    _pool_role_args(grid_join_p)


def _register_agents_parser(sub) -> None:
    agents_p = sub.add_parser("agents", help="Discover agents in the mesh (ls)")
    agents_sub = agents_p.add_subparsers(dest="agents_command")
    agents_ls = agents_sub.add_parser("ls", help="List every agent in the mesh + its inference backend")
    agents_ls.add_argument("--format", choices=["table", "json"], default="table")
    agents_ls.add_argument("--refresh", action="store_true", help="Force remote mesh discovery refresh")


def _register_commands(sub):
    """Register all CLI subcommands on the given subparsers group.

    Shared between main() (for execution) and build_command_manifest() (for introspection).
    """
    # adk start — the main entry point for everyone
    start_p = sub.add_parser("start", help="Start chatting with your codebase (zero config)")
    start_p.add_argument("path", nargs="?", default=".", help="Project directory (default: current)")
    start_p.add_argument("--model", help="Model: deepseek-flash, deepseek-pro, local, openrouter, or a model slug")
    start_p.add_argument("--provider", help="Provider: local (the AitherOS spine, default), "
                         "openai, anthropic, openrouter, deepseek")
    start_p.add_argument("--mcp", action="store_true", help="Connect to AitherOS MCP gateway (1200+ tools)")

    # aither init
    init_p = sub.add_parser("init", help="Scaffold a new agent project")
    init_p.add_argument("name", nargs="?", default="my-agent", help="Project/agent name")
    init_p.add_argument("-d", "--directory", help="Target directory (default: ./<name>)")

    # aither new <template> — scaffold a full template app (e.g. deep-research)
    new_p = sub.add_parser("new", help="Scaffold a full template app (e.g. deep-research, flue)")
    new_p.add_argument("template", help="Template name: deep-research, or flue (a Flue "
                                        "TypeScript agent wired to the platform)")
    new_p.add_argument("-d", "--directory", help="Target directory (default: ./<template>)")

    # aither run
    run_p = sub.add_parser("run", help="Start the agent server")
    run_p.add_argument("-i", "--identity", help="Agent identity")
    run_p.add_argument("-p", "--port", type=int, help="Server port")
    run_p.add_argument("--host", help="Server host")
    run_p.add_argument("-b", "--backend", help="LLM backend")
    run_p.add_argument("-m", "--model", help="Model name")
    run_p.add_argument("-f", "--fleet", help="Fleet YAML config")
    run_p.add_argument("-a", "--agents", help="Comma-separated agent identities")
    run_p.add_argument("--bot", default=None, help="Serve a declarative bot directory (bot.yaml)")
    run_p.add_argument("--bot-backend", default=None, help="Override LLM backend for --bot")
    run_p.add_argument("--bot-prefix", default="", help="Optional URL prefix for --bot")
    run_p.add_argument("--mesh", action="store_true",
                       help="Enable mesh hosting (advertise tools/inference to connected desktop)")
    run_p.add_argument("--crystal", metavar="SCOPE", default="",
                       help="Crystallize compacted context into awm at SCOPE and recall it "
                            "every turn ({agent} = the agent name), e.g. "
                            "'aitherium:{agent}:myproject'")
    run_p.add_argument("--crystal-db", default="", help="awm SQLite path for --crystal")
    run_p.add_argument("--crystal-graph", default="", metavar="ROOT",
                       help="with --crystal: also recall awgraph symbols from ROOT's index")
    run_p.add_argument("--crystal-no-embed", action="store_true",
                       help="with --crystal: keyword recall only, no embedder")

    # adk image — generate on local backends (ComfyUI/Sana/SD.Next). The handler
    # lives in adk/images.py (cmd_image) so the daemon and the CLI share one
    # implementation; this was the wiring the local-image-generation skill
    # advertised for months while nothing registered it (2026-08-25).
    image_p = sub.add_parser(
        "image", help="Generate an image on a local backend (ComfyUI/Sana/SD.Next)")
    image_p.add_argument("--backends", action="store_true",
                         help="list which lanes can actually generate")
    image_p.add_argument("prompt", nargs="*", help="what to draw")
    image_p.add_argument("--width", type=int, default=768)
    image_p.add_argument("--height", type=int, default=768)
    image_p.add_argument("--steps", type=int, default=20)
    image_p.add_argument("--cfg", type=float, default=6.0)
    image_p.add_argument("--seed", type=int, default=None)
    image_p.add_argument("--model", default="", help="checkpoint to use")
    image_p.add_argument("--backend", default="", help="force a lane id")
    image_p.add_argument("--negative", default="")
    image_p.add_argument("--out", default="", help="output PNG path")

    # adk up — one command: run a persistent, fleet-connected agent
    up_p = sub.add_parser(
        "up", help="Run a persistent agent connected to your AitherOS fleet (one command)")
    # default=None, not "aither": cmd_up must tell an EXPLICIT identity from none,
    # because none lets a company login run as its company's synced persona.
    up_p.add_argument("--identity", default=None,
                      help="Agent identity (default: your company's persona when your login "
                           "has a synced company pack, else aither)")
    up_p.add_argument("--no-tenant-persona", action="store_true", dest="no_tenant_persona",
                      help="Run the generic 'aither' agent even when your login's company "
                           "pack is synced")
    up_p.add_argument("--brain-pack", dest="brain_pack", default="",
                      help="brain_pack.yaml (or a directory holding one) the agent loads; "
                           "default: ./brain_pack.yaml when present")
    up_p.add_argument("--name", help="Fleet label for this agent (default: <hostname>-adk)")
    up_p.add_argument("--provider", help="Cloud provider if no local LLM: "
                      "openai/anthropic/deepseek (never auto-picked)")
    up_p.add_argument("--model", help="Model name (default: the provider's default)")
    up_p.add_argument("--port", type=int, default=8080, help="Local port for aither-serve (default: 8080)")
    up_p.add_argument("--yes", "--non-interactive", action="store_true", dest="yes",
                      help="Non-interactive: zero prompts, machine-readable JSON (for AI agents/CI)")
    up_p.add_argument("--foreground", action="store_true",
                      help="Block the terminal instead of detaching")
    up_p.add_argument("--no-persist", action="store_true",
                      help="Do not install a reboot-autostart entry")
    up_p.add_argument("--force", action="store_true", help="Restart even if an agent is already running")
    up_p.add_argument("--offline", action="store_true",
                      help="Sovereign/local-only: no tunnel, no portal (or set AITHER_OFFLINE=1)")
    up_p.add_argument("--no-register", action="store_true",
                      help="Run locally only — no tunnel, no fleet registration")
    up_p.add_argument("--no-room", action="store_true", dest="no_room",
                      help="Do not join your company's room (a login that belongs to a "
                           "company joins it by default)")
    up_p.add_argument("--require-register", action="store_true",
                      help="Fail (non-zero) if the fleet registration cannot complete")
    up_p.add_argument("--token", help="Portal token for registration (else 'adk login' / $AITHER_PORTAL_TOKEN)")
    up_p.add_argument("--auth-token", help="Callback bearer the control plane presents back (minted if omitted)")
    up_p.add_argument("--passphrase", "--pin", dest="passphrase",
                      help="Memorable secret to authenticate remote chat (else a random token is minted). "
                           "Enter it on the chat page's access gate from your phone.")
    up_p.add_argument("--email", help="Email the phone-ready access link to this address once the "
                                      "tunnel is up (uses configured SMTP; else saved notify_email).")
    up_p.add_argument("--approve", help="Comma-list of tools that pause for approval (default: file_write,shell_exec,shell)")
    up_p.add_argument("--portal", default=_control_plane(), help="Control-plane base URL")
    up_p.add_argument("--login-url", help="Device-flow login base URL")
    up_p.add_argument("--register-url", help="Full fleet-register URL (overrides --portal)")
    up_p.add_argument("--reach", choices=["auto", "tunnel", "mesh"], default="auto",
                      help="Connectivity mode: auto (prefer Tailnet mesh IP, else Cloudflare tunnel), mesh, or tunnel")
    up_p.add_argument("--dry-run", action="store_true", help="Show what would happen without starting anything")

    # adk bonsai-local — one command: run Bonsai-27B locally on :8090 (the ladder's local tier)
    # adk publish-preflight — every check that can fail BEFORE an upload.
    # Separate from any publish command on purpose: an upload is the only
    # irreversible step, and this deliberately does not perform it.
    pf_p = sub.add_parser(
        "publish-preflight",
        help="Check a package can actually be published: an interpreter that "
             "meets requires-python, and a wheel that installs AND imports")
    pf_p.add_argument("path", nargs="?", default=".",
                      help="Package directory (default: the current one)")
    pf_p.add_argument("--import-name", default="",
                      help="Module to import, when it legitimately differs "
                           "from the distribution name")
    pf_p.add_argument("--diagnose", default="",
                      help="Translate a publish error into its cause instead "
                           "of running the checks")

    bonsai_p = sub.add_parser(
        "bonsai-local",
        help="Run a Bonsai model on your own computer (:8090), natively — any size, "
             "GPU or CPU, no container needed")
    bonsai_p.add_argument("--port", type=int, default=BONSAI_LOCAL_PORT,
                          help=f"Port to serve on, loopback only (default: {BONSAI_LOCAL_PORT})")
    bonsai_p.add_argument("--model", default="", choices=list(BONSAI_LOCAL_MODEL_CHOICES),
                          help="bonsai-1.7b | bonsai-4b | bonsai-8b | bonsai-27b (Bonsai 1, "
                               "Q1_0) | bonsai2-27b (PQ2_0 on CUDA/Metal, PTQ1_0 on "
                               "CPU/Vulkan). Omitted = --auto. ling-tiny-8b: --container only")
    bonsai_p.add_argument("--auto", action="store_true",
                          help="Pick the largest size that fits this computer's GPU memory "
                               "(or RAM when nothing fits the GPU); the default")
    bonsai_p.add_argument("--backend", choices=["cpu", "cuda", "vulkan", "metal"], default="",
                          help="Force the llama.cpp build instead of detecting it")
    bonsai_p.add_argument("--quant", choices=["Q1_0", "PQ2_0", "PTQ1_0"], default="",
                          help="Force the weight file (Bonsai 2: PQ2_0 or PTQ1_0)")
    bonsai_p.add_argument("--status", action="store_true",
                          help="What fits here, what is installed and whether it answers")
    bonsai_p.add_argument("--json", action="store_true",
                          help="Machine-readable output (the Desk app reads this)")
    bonsai_p.add_argument("--remove", action="store_true",
                          help="Stop the local model and remove its autostart")
    bonsai_p.add_argument("--purge", action="store_true",
                          help="With --remove: also delete the downloaded weights and server")
    bonsai_p.add_argument("--no-autostart", action="store_true",
                          help="Start it now only; do not start it at sign-in")
    bonsai_p.add_argument("--no-smoke", action="store_true",
                          help="Skip the chat + tool-call check after it starts")
    bonsai_p.add_argument("--no-configure", action="store_true",
                          help="Do not make bonsai-local your default adk backend")
    bonsai_p.add_argument("--container", action="store_true",
                          help="Run the Docker image instead (bonsai2-27b, bonsai-27b or "
                               "ling-tiny-8b); the pre-native path")
    bonsai_p.add_argument("--dry-run", action="store_true", help="Show what would run without starting anything")
    bonsai_p.add_argument("--stop", action="store_true",
                          help="Stop the local model (with --container: remove the container)")

    # adk down — stop the agent started by `adk up`
    # adk sandbox — self-host AitherSandbox and link it to your portal (optional)
    sb_p = sub.add_parser("sandbox",
                          help="Self-host AitherSandbox + link it to your portal (optional safe-testing)")
    sb_sub = sb_p.add_subparsers(dest="sandbox_action")
    sb_up = sb_sub.add_parser("up", help="Deploy the sandbox container, open a tunnel, register with the portal")
    sb_up.add_argument("--name", help="Portal label (default: <hostname>-sandbox)")
    sb_up.add_argument("--port", type=int, default=8131, help="Local port (default: 8131)")
    sb_up.add_argument("--yes", "--non-interactive", action="store_true", dest="yes",
                       help="Non-interactive: machine-readable JSON")
    sb_up.add_argument("--no-register", action="store_true",
                       help="Local-only — no tunnel, no portal registration")
    sb_up.add_argument("--token", help="Portal token for registration (else $AITHER_PORTAL_TOKEN)")
    sb_up.add_argument("--portal", default=_control_plane(), help="Control-plane base URL")
    # BYOK. A stranger arrives with OpenAI credits; without these the container
    # started with no llm env at all and could only use what the image baked.
    sb_up.add_argument("--backend", choices=["openai", "anthropic", "deepseek", "gateway"],
                       help="LLM backend for the sandbox, e.g. --backend openai")
    sb_up.add_argument("--base-url", dest="base_url",
                       help="OpenAI-compatible base URL (default: the backend's own)")
    sb_up.add_argument("--api-key", dest="api_key",
                       help="Key for that backend; defaults to the matching "
                            "*_API_KEY in your environment. Passed to the container "
                            "as env, never on its command line.")
    sb_sub.add_parser("down", help="Stop the sandbox container + tunnel")
    sb_sub.add_parser("status", help="Show sandbox state + linked URL")

    # adk kvholder — lend this device's memory to another host's context window (PATN v3)
    from adk.kvholder_cli import register as _register_kvholder
    _register_kvholder(sub)

    down_p = sub.add_parser("down", help="Stop the agent + tunnel and remove its autostart")
    down_p.add_argument("--keep-autostart", action="store_true",
                        help="Stop now but leave the reboot-autostart entry in place")

    # adk reregister — re-register endpoints with their A2A public keys
    reregister_p = sub.add_parser(
        "reregister",
        help="Re-register endpoint(s) with A2A public keys (backfill for existing endpoints)")
    reregister_group = reregister_p.add_mutually_exclusive_group(required=True)
    reregister_group.add_argument("--name", help="Re-register one endpoint by name")
    reregister_group.add_argument("--all", action="store_true",
                                 help="Re-register all endpoints for this agent")
    reregister_p.add_argument("--token", help="Portal token (or $AITHER_PORTAL_TOKEN / 'adk login')")
    reregister_p.add_argument("--portal", default=_control_plane(),
                              help="Portal URL (default: veil.aitherium.com)")

    # adk stack — unified AitherOS stack setup/sync/status + legacy consumer stack
    stack_p = sub.add_parser(
        "stack",
        help="Sync, check, and bring up the full local AitherOS stack (up|sync|status) or supervise Room+llama.cpp",
    )
    stack_p.add_argument("--interval", type=int, default=10,
                         help="Health check interval in seconds for legacy consumer stack (default: 10)")
    stack_p.add_argument("--no-sync", action="store_true",
                         help="Skip the license-driven pack sync before starting legacy consumer stack")
    from adk.stack_setup import add_stack_subparsers as _add_stack_subparsers
    _add_stack_subparsers(stack_p)

    # adk wizard — first-run setup
    wizard_p = sub.add_parser("wizard", help="First-run wizard — hardware detection, setup recommendations, auth token")
    wizard_p.add_argument("--yes", action="store_true",
                         help="Non-interactive mode: accept defaults without prompts")
    wizard_p.add_argument("--gui", action="store_true",
                         help="Launch the point-and-click wizard window (no terminal needed)")

    # aither register
    register_p = sub.add_parser("register", help="Create a new Aitherium account")
    register_p.add_argument("--email", help="Account email (prompted if omitted)")
    register_p.add_argument("--password", help="Account password (prompted if omitted)")

    # adk home (Agent Home: host your own agent, join games)
    from adk.home.cli import register_parser as _register_home
    _register_home(sub)

    # adk awconnect install|status|path (the browser extension; `connect` is taken)
    from adk.awconnect_setup import register_parser as _register_awconnect
    _register_awconnect(sub)

    # adk learn [play] (Aither Learn for a child's terminal) and adk bonsai setup
    # --device phone (optional on-device model). Both light: httpx/stdlib only.
    from adk.learn_cli import register_parser as _register_learn
    _register_learn(sub)
    from adk.bonsai_phone import register_parser as _register_bonsai
    _register_bonsai(sub)
    from adk.commands.pool import register_parser as _register_pool
    _register_pool(sub)
    # adk connectors (list / status / connect / grant). httpx only.
    from adk.connectors_cli import register_parser as _register_connectors
    _register_connectors(sub)

    # adk login
    login_p = sub.add_parser("login", help="Authenticate with Aitherium (browser device flow)")
    login_p.add_argument("--email", help="Use email/password instead of browser flow")
    login_p.add_argument("--password", help="Password (prompted if --email given without it)")
    login_p.add_argument("--tenant", "-t", default="",
                         help="Required tenant slug or ID (e.g. tnt_garg, aitherium); fails closed on mismatch")
    login_p.add_argument("--workspace", default="",
                         help="Optional workspace ID or slug to bind this session to")
    login_p.add_argument("--scope", action="append", default=None,
                         help="Requested scope(s), space/comma-separated or repeatable "
                              "(default: least-privilege 'whoami chat packs:read'; e.g. --scope 'whoami chat film-desk')")
    login_p.add_argument("--github", action="store_true",
                         help="Sign in with your GitHub identity (device flow)")
    login_p.add_argument("--api-key", help="Save an API key directly (no login flow)")
    login_p.add_argument("--no-sync", action="store_true",
                         help="Skip auto-syncing your secrets vault after login")
    login_p.add_argument("--portal-url", default="",
                         help="Portal/Identity URL (default: api.aitherium.com)")

    # adk license — the license follows the Aitherium account
    license_p = sub.add_parser(
        "license", help="Show or sync your license (purchases follow your Aitherium account)")
    license_sub = license_p.add_subparsers(dest="license_command")
    lic_sync_p = license_sub.add_parser("sync", help="Refresh the license from your account")
    lic_sync_p.add_argument("--portal-url", default="", help="Portal/Identity URL")
    lic_sync_p.add_argument("--json", action="store_true")
    lic_status_p = license_sub.add_parser("status", help="Tier and packs in effect")
    lic_status_p.add_argument("--json", action="store_true")
    lic_inst_p = license_sub.add_parser(
        "install", help="Offline activation: install a license key ('-' reads stdin)")
    lic_inst_p.add_argument("license_key", help="The license text or key")

    # adk pair — node-initiated pairing (the code IS the credential; no login here)
    pair_p = sub.add_parser(
        "pair",
        help="Pair this machine with the portal as an inference node (6-char code from the portal)")
    pair_p.add_argument(
        "code", nargs="?", default="",
        help="Pairing code shown in the signed-in portal tab ('-' reads it from stdin; "
             "omit it to read $AITHER_PAIR_CODE: argv is visible to every process)")
    pair_p.add_argument(
        "--inference-url", default="",
        help="Advertise this OpenAI-compatible server (default: probe the usual ports)")
    pair_p.add_argument("--portal", default="",
                        help="Portal base URL (default: pair directly with Identity)")
    pair_p.add_argument(
        "--node-class", choices=["phone", "laptop", "desktop", "deck", "spark", "sovereign"],
        default=None, help="What this device is (default: detected from the hardware)")
    pair_p.add_argument(
        "--no-autostart", action="store_true",
        help="Do not install the per-user heartbeat autostart (python -m adk.node_beat)")
    pair_p.add_argument(
        "--join", action="store_true",
        help="No code: ask to join and approve on your phone by matching a six-digit "
             "number (not signed in here: shows a code/QR a member approves)")

    # adk pair-mode — advertise on the LAN so a member's device can approve this one
    from adk.lan_pair import add_parser as _add_pair_mode
    _add_pair_mode(sub)

    # adk onboard-remote — add a computer this machine can SSH into (no typing on it)
    from adk.remote_onboard import add_parser as _add_onboard_remote
    _add_onboard_remote(sub)

    # adk whoami
    _whoami = sub.add_parser(
        "whoami", help="Show current auth status, config and entitlement tier")
    # The portal's quickstart advertises a "verify auth + entitlement" step. It
    # advertised `aither entitlement --refresh --json`, which was wrong twice
    # over: there is no `aither` console script (the wheel declares adk, adk-py,
    # awdk, adk-serve, adk-workspace, adk-bug, adk-shell) and no
    # `entitlement` subcommand. Rather than downgrade the docs to a command that
    # does not answer the question, whoami now answers it.
    _whoami.add_argument("--json", action="store_true",
                         help="machine-readable output (exit 0 = authenticated)")
    # Deliberately no --refresh: see cmd_whoami. There is no endpoint to
    # refresh from, and a flag that silently does nothing is worse than its
    # absence for the one user who runs it right after paying.

    # adk logout
    sub.add_parser("logout", help="Clear saved auth tokens")

    # adk balance — show Aitherium credit account info
    for _name in ("balance", "wallet"):
        _bp = sub.add_parser(_name, help="Your Aitherium wallet: balance, bought/earned/spent, how to buy")
        _bp.add_argument("--ledger", type=int, default=0, metavar="N",
                         help="Also show the last N ledger rows")
        _bp.add_argument("--json", action="store_true", help="Machine-readable output")
        _bp.add_argument("--gateway", default=None, help="Gateway URL (default gateway.aitherium.com)")

    # adk ambient — terminal sensor for the ambient expertise loop
    ambient_p = sub.add_parser(
        "ambient",
        help="Make the agent an expert on what you're doing in this terminal",
    )
    ambient_sub = ambient_p.add_subparsers(dest="ambient_command")
    amb_install = ambient_sub.add_parser(
        "install", help="Add the shell hook to your profile (opt-in)"
    )
    amb_install.add_argument(
        "--shell", choices=["powershell", "bash"],
        default="powershell" if os.name == "nt" else "bash",
    )
    amb_uninstall = ambient_sub.add_parser("uninstall", help="Remove the shell hook")
    amb_uninstall.add_argument(
        "--shell", choices=["powershell", "bash"],
        default="powershell" if os.name == "nt" else "bash",
    )
    amb_report = ambient_sub.add_parser(
        "report", help="Report one finished command (called by the shell hook)"
    )
    amb_report.add_argument("--payload", required=True, help="JSON from the hook")
    amb_brief = ambient_sub.add_parser(
        "brief", help="What does the agent already know about this?"
    )
    amb_brief.add_argument("locator", help="Command, URL, or window title")
    amb_brief.add_argument("--surface", default="terminal")
    ambient_sub.add_parser("status", help="Show ambient loop stats and engine health")

    # adk x-session — bootstrap / inspect the browser-transport X session
    x_session_p = sub.add_parser(
        "x-session", help="Bootstrap the autonomous X poster's logged-in session"
    )
    x_session_sub = x_session_p.add_subparsers(dest="x_session_command")
    x_import_p = x_session_sub.add_parser(
        "import", help="Verify and store an exported logged-in x.com session"
    )
    x_import_p.add_argument(
        "--state", required=True, help="Path to a Playwright storage_state JSON"
    )
    x_session_sub.add_parser("status", help="Is the stored X session logged in right now?")

    # adk decide — decision cards: a structured ask instead of a wall of prose.
    # Registered with REMAINDER so every flag stays defined in exactly one place
    # (adk/decisions/cli.py). Duplicating them here would let the two drift, and a
    # flag that silently does nothing is worse than a flag that does not exist.
    decide_p = sub.add_parser(
        "decide",
        help="Human Decision Cards — raise/list/answer structured asks (automated typed-decision ladder + Brier ledger: use `awdecide`)",
        add_help=False,
    )
    decide_p.add_argument("decide_args", nargs=argparse.REMAINDER,
                          help="ask | list | show | answer | cancel | watch | sweep")

    # adk storage — the awstorage brick (scan / inventory / diff / propose / apply
    # with a reversible quarantine). Same REMAINDER pass-through shape as `decide`:
    # awstorage owns its own parser, so no flag is defined twice.
    storage_p = sub.add_parser(
        "storage",
        help="Storage inventory — scan a drive, rank what fills it, diff, propose, apply",
        add_help=False,
    )
    storage_p.add_argument("storage_args", nargs=argparse.REMAINDER,
                           help="scan | inventory | diff | propose | approve | apply | "
                                "quarantine | revert | graph")

    # adk family-drive — the family drive (`adk storage drive` spelled as one verb):
    # keys, files, copy rules, backup now|status|restore|drill. Same pass-through shape.
    fdrive_p = sub.add_parser(
        "family-drive",
        help="The family drive — keys, files, copy rules, backup and restore",
        add_help=False,
    )
    fdrive_p.add_argument("family_drive_args", nargs=argparse.REMAINDER,
                          help="key | put | get | ls | rm | rules | backup")

    # adk bricks — see, upgrade, test and roll back the Aither World bricks on this
    # machine. Same REMAINDER pass-through as `decide`/`storage`: adk/bricks.py owns
    # its parser, so no flag is defined twice.
    bricks_p = sub.add_parser(
        "bricks",
        help=(
            "Aither World bricks and the awnix OS — list, outdated, "
            "upgrade (tested, auto-rollback), rollback"
        ),
        add_help=False,
    )
    bricks_p.add_argument("bricks_args", nargs=argparse.REMAINDER,
                          help="list | outdated | upgrade | test | rollback | os | history")

    # adk lookout — watch Slack / Linear triage / JSONL streams and step in
    # without an @mention; its own parser owns the flags.
    lookout_p = sub.add_parser(
        "lookout",
        # 3.8.31 shipped this verb as `mothership`; keep that spelling working.
        aliases=["mothership"],
        help="Watch Slack, Linear triage or event streams; step in when help is wanted",
        add_help=False,
    )
    lookout_p.add_argument("lookout_args", nargs=argparse.REMAINDER,
                              help="run | judge | ledger")

    # adk discover -- one ranked answer to "what tools, skills, packs do I have for X?"
    discover_p = sub.add_parser(
        "discover",
        help="Find tools, skills, packs and agents for a task (build | query | check)",
        add_help=False,
    )
    discover_p.add_argument("discover_args", nargs=argparse.REMAINDER,
                            help="build | query \"<task>\" | check | --self-test")

    # adk catalog -- the unified catalog (packs, agents, brain packs, awpacks,
    # bundles), read from local files; adk.catalog parses every flag itself.
    catalog_p = sub.add_parser(
        "catalog",
        help="Browse and install catalog entries: packs, agents, bundles (list | get | install)",
        add_help=False,
    )
    catalog_p.add_argument("catalog_args", nargs=argparse.REMAINDER,
                           help="list | get ID | install ID")

    # adk mobile — Android/iOS end-to-end tests (Maestro) that keep a proof dir.
    mobile_p = sub.add_parser(
        "mobile",
        help="Test Android/iOS apps end to end (Maestro) and keep screenshots as proof",
        add_help=False,
    )
    mobile_p.add_argument("mobile_args", nargs=argparse.REMAINDER,
                          help="devices | shot | test FLOW")

    # adk link — ONE way to link this machine to aitherium.com for every surface on
    # it (awdesk, awsh, adk): device grant -> the shared sign-in -> the role-aware
    # link bundle. adk/link.py owns its parser (REMAINDER, like `bricks`).
    link_p = sub.add_parser(
        "link",
        help="link this machine to aitherium.com (one sign-in, role-aware bundle)",
        add_help=False,
    )
    link_p.add_argument("link_args", nargs=argparse.REMAINDER,
                        help="start | poll <device_code> | status | refresh")

    # adk autoupdate — consent for the daemons' self-restart onto validated new code
    # (adk/self_update.py owns its parser). OFF until the person running them opts in.
    autoupdate_p = sub.add_parser(
        "autoupdate",
        help="opt in/out of daemons restarting onto validated new code (status|on|off|apply)",
        add_help=False,
    )
    autoupdate_p.add_argument("autoupdate_args", nargs=argparse.REMAINDER,
                              help="status | on | off | apply")

    # adk harness — AitherShell core: one shell that drives every coding shell
    shell_p = sub.add_parser(
        "harness",
        help="AitherShell — drive Claude Code, other coding harnesses, agents and real terminals",
    )
    shell_p.add_argument("--url", default="", help="Harness daemon URL (default 127.0.0.1:8362)")
    shell_p.add_argument("--token", default="", help="Daemon bearer token")
    shell_p.add_argument("--auto-start", dest="auto_start", action="store_true",
                         help="Auto-start local loopback daemon on cold start (default on)")
    shell_p.add_argument("--no-auto-start", dest="no_auto_start", action="store_true",
                         help="Do not auto-start local loopback daemon when unreachable")
    shell_sub = shell_p.add_subparsers(dest="shell_command")

    sh_serve = shell_sub.add_parser("serve", help="Run the harness daemon")
    sh_serve.add_argument("--host", default="", help="Bind host (default 127.0.0.1)")
    sh_serve.add_argument("--port", type=int, default=0, help="Bind port (default 8362)")

    sh_ensure = shell_sub.add_parser("ensure", help="Idempotently start local loopback harness daemon")
    sh_ensure.add_argument("--timeout", type=float, default=20.0, help="Health-wait timeout in seconds")
    sh_ensure.add_argument("--json", action="store_true", help="Machine-readable output")

    for _hname in ("health", "status"):
        sh_health = shell_sub.add_parser(_hname, help="Read-only health probe of the harness daemon")
        sh_health.add_argument("--json", action="store_true", help="Machine-readable output")

    sh_harnesses = shell_sub.add_parser("harnesses", help="What this box can drive")
    sh_harnesses.add_argument("--versions", action="store_true", help="Probe versions too")

    shell_sub.add_parser("agents", help="Sovereign agent roster")
    sh_skills = shell_sub.add_parser(
        "skills", help="Skills and slash commands a session can be handed "
                       "(<cwd>/.claude then ~/.claude)")
    sh_skills.add_argument("--cwd", default="", help="Project whose .claude to read")
    shell_sub.add_parser("profiles", help="Model profiles usable per session")
    shell_sub.add_parser("list", help="Live sessions")

    sh_new = shell_sub.add_parser("new", help="Start a session")
    sh_new.add_argument("--harness", default="claude",
                        help="claude|claude-tty|gemini|terminal|sandbox|aither|awdk|group "
                             "(awdk = this host's own agent loop on adk serve :9001) "
                             "(claude-tty = the real interactive Claude Code TUI, "
                             "daemon-owned and steerable immediately)")
    sh_new.add_argument("--cwd", default="", help="Working directory")
    sh_new.add_argument("--model-profile", dest="model_profile", default="",
                        help="Per-session model profile")
    sh_new.add_argument("--model", default="", help="Explicit model id")
    sh_new.add_argument("--permission-mode", dest="permission_mode", default="",
                        help="Harness permission mode")
    sh_new.add_argument("--title", default="", help="Tab title")
    sh_new.add_argument("--agent", default="", help="Sovereign agent id (harness=aither)")
    sh_new.add_argument("--participants", default="", help="Comma list of agents (harness=group)")
    sh_new.add_argument("--skill", default="",
                        help="Hand the session a skill or slash command by name "
                             "(see `adk shell skills`)")
    sh_new.add_argument("--skill-arguments", dest="skill_arguments", default="",
                        help="Text substituted for $ARGUMENTS in the skill")
    sh_new.add_argument("--target", default="", help="Container name (harness=sandbox)")
    sh_new.add_argument(
        "--account",
        default="",
        help="Antigravity account selector (<slot|alias|email|auto>) for isolated agy-swap-rs sessions",
    )
    sh_new.add_argument("--attach", action="store_true", help="Attach after creating")
    sh_new.add_argument("--extra-args", dest="extra_args", nargs="*", default=[],
                        help="Extra argv for the program (harness=claude-tty|terminal)")

    sh_send = shell_sub.add_parser("send", help="Send a turn to a session")
    sh_send.add_argument("session_id")
    sh_send.add_argument("text")

    sh_attach = shell_sub.add_parser("attach", help="Follow a session's event stream")
    sh_attach.add_argument("session_id")
    sh_attach.add_argument("--since", type=int, default=0, help="Resume from this seq")
    sh_attach.add_argument("--follow", action="store_true", help="Keep following past turn end")

    sh_kill = shell_sub.add_parser("kill", help="Stop a session")
    sh_kill.add_argument("session_id")

    sh_agy = shell_sub.add_parser(
        "agy-accounts",
        help="Inspect or rotate multi-account Antigravity pools via agy-swap-rs",
    )
    sh_agy.add_argument(
        "agy_action",
        nargs="?",
        default="summary",
        choices=[
            "summary",
            "status",
            "list",
            "limits",
            "recommend",
            "resolve-route",
            "rotate-after-failure",
            "next",
            "switch",
        ],
        help="Account action (default: summary)",
    )
    sh_agy.add_argument("--account", default="", help="Account selector (<slot|alias|email>)")
    sh_agy.add_argument("--family", default="", help="Model family (gemini|claude|gpt|argon)")
    sh_agy.add_argument("--reason", default="", help="Failure reason (rotate-after-failure)")
    sh_agy.add_argument("--refresh", action="store_true", help="Force live quota refresh")
    sh_agy.add_argument("--force", action="store_true", help="Force switch even in manual mode")
    sh_agy.add_argument("--apply", action="store_true", help="Apply recommendation")

    sh_tell = shell_sub.add_parser(
        "tell", help="Say something to ONE named session (nick, session id or prefix)")
    sh_tell.add_argument("target", help="claude-<first8> nick, a session id, or a unique prefix")
    sh_tell.add_argument("text", help="What to say -- delivered as one complete turn")
    sh_tell.add_argument("--dry-run", dest="dry_run", action="store_true",
                         help="Resolve and show what would happen; send nothing")
    sh_tell.add_argument("--await", dest="await", type=int, default=0,
                         help="Seconds to wait and echo the session's reply to the relay")

    sh_wrap = shell_sub.add_parser("wrap", help="Terminal-resident daemon session (bridge stdin/stdout to daemon)")
    sh_wrap.add_argument("--harness", default="claude", help="Harness type (default: claude)")
    sh_wrap.add_argument("--cwd", default="", help="Working directory")
    sh_wrap.add_argument("--model", default="", help="Model profile or id")
    sh_wrap.add_argument("--resume", default="", help="Resume a previous session by id")
    sh_wrap.add_argument("--title", default="", help="Session title in daemon")

    sh_mod = shell_sub.add_parser(
        "mod", help="The Claude Code mod: run any harness as a native Claude Code subagent")
    sh_mod.add_argument("mod_action", nargs="?", default="status",
                        choices=["status", "install", "uninstall", "smoke"],
                        help="status (default; exit 1 when not active), install, uninstall, "
                             "smoke (two real Claude Code runs; spends tokens)")
    sh_mod.add_argument("--harness", default="opencode",
                        help="smoke: which harness the live run must be answered by")

    # adk harness parts -- the composed harness, as this machine has it. Reads the
    # umbrella block from the vendored family.json; needs no daemon and no network.
    sh_parts = shell_sub.add_parser(
        "parts", help="Which parts of the composed harness are installed here, at "
                      "what version, and the install line for each missing one")
    sh_parts.add_argument("--json", action="store_true", help="machine-readable output")

    sh_install = shell_sub.add_parser(
        "install", help="Install missing composed harness bricks via uv tool / pip")
    sh_install.add_argument("--dry-run", dest="dry_run", action="store_true",
                            help="Show install plan without executing")
    sh_install.add_argument("--upgrade", action="store_true",
                            help="Upgrade composed bricks even if already installed")
    sh_install.add_argument("--only", default="",
                            help="Comma-separated subset of brick ids to install")
    sh_install.add_argument("--installer", choices=["auto", "uv", "pip"], default="auto",
                            help="Installer backend (default: auto)")
    sh_install.add_argument("-y", "--yes", action="store_true",
                            help="Non-interactive confirmation")
    sh_install.add_argument("--json", action="store_true", help="Machine-readable output")

    from adk.up import add_parser as _add_harness_up_parser
    _add_harness_up_parser(shell_sub)

    # adk fusion — AitherOS Fusion presets, policy, usage & task runs (:8150 / :8362 fallback)
    fusion_p = sub.add_parser(
        "fusion",
        help="AitherOS Fusion — local-first multi-tier presets, policy, usage & task runs",
    )
    fusion_p.add_argument("--router-url", dest="router_url", default="",
                          help="awrouter URL (default: $AWROUTER_URL or $AITHER_ROUTER_URL or https://127.0.0.1:8150)")
    fusion_p.add_argument("--harness-url", dest="harness_url", default="",
                          help="Fallback awsh harness URL (default: $AITHER_HARNESS_URL or http://127.0.0.1:8362)")
    fusion_p.add_argument("--tenant", dest="tenant_id", default="", help="Optional tenant id header")
    fusion_p.add_argument("--workspace", dest="workspace_id", default="", help="Optional workspace id header")
    fusion_p.add_argument("--json", dest="json", action="store_true", default=False,
                          help="Machine-readable JSON output")
    fusion_sub = fusion_p.add_subparsers(dest="fusion_command")

    fu_presets = fusion_sub.add_parser("presets", help="List available Fusion presets and cost baselines")
    fu_presets.add_argument("--json", dest="json", action="store_true", default=argparse.SUPPRESS,
                            help="Machine-readable JSON output")

    fu_policy = fusion_sub.add_parser("policy", help="Inspect or update active Fusion routing/spend policy")
    fu_policy.add_argument("--preset", choices=["sovereign", "balanced", "max"], default="",
                           help="Apply preset (sovereign|balanced|max)")
    fu_policy.add_argument("--allow-cloud", dest="allow_cloud_egress", action="store_true", default=None,
                           help="Allow cloud egress for Tier-1/Tier-2")
    fu_policy.add_argument("--no-cloud", dest="allow_cloud_egress", action="store_false",
                           help="Disable cloud egress (strict $0 local)")
    fu_policy.add_argument("--max-task-usd", dest="max_task_usd", type=float, default=None,
                           help="Per-task USD spend cap")
    fu_policy.add_argument("--daily-cap-usd", dest="daily_cap_usd", type=float, default=None,
                           help="Daily workspace USD spend cap")
    fu_policy.add_argument("--json", dest="json", action="store_true", default=argparse.SUPPRESS,
                           help="Machine-readable JSON output")

    fu_usage = fusion_sub.add_parser("usage", help="Show Fusion token/spend usage and daily budget")
    fu_usage.add_argument("--json", dest="json", action="store_true", default=argparse.SUPPRESS,
                          help="Machine-readable JSON output")

    fu_run = fusion_sub.add_parser("run", help="Run a coding or QA task through AitherOS Fusion")
    fu_run.add_argument("task", help="Task prompt / goal to execute")
    fu_run.add_argument("--preset", choices=["sovereign", "balanced", "max"], default="",
                        help="Preset override (default: active workspace policy)")
    fu_run.add_argument("--mode", choices=["code_edit", "qa"], default="code_edit",
                        help="Execution mode (default: code_edit)")
    fu_run.add_argument("--cwd", default=".", help="Workspace directory (default: .)")
    fu_run.add_argument("--budget-seconds", dest="budget_seconds", type=float, default=600.0,
                        help="Wall-clock budget in seconds (default: 600)")
    fu_run.add_argument("--json", dest="json", action="store_true", default=argparse.SUPPRESS,
                        help="Machine-readable JSON output")

    sh_pair = shell_sub.add_parser(
        "pair", help="Pair the awconnect browser extension: approve a code, list, revoke")
    sh_pair.add_argument("pair_action", nargs="?", default="pending",
                         choices=["pending", "approve", "revoke"],
                         help="pending (default), approve <code>, revoke (all awconnect tokens)")
    sh_pair.add_argument("code", nargs="?", default="", help="the 6-digit code awconnect shows")

    # adk claude-model — switch Claude Code backend (DeepSeek/Kimi/local/Anthropic)
    claude_model_p = sub.add_parser(
        "claude-model",
        help="Switch Claude Code between DeepSeek, Kimi, local AitherOS models, and Anthropic",
    )
    claude_model_sub = claude_model_p.add_subparsers(dest="claude_model_command")
    cm_list_p = claude_model_sub.add_parser("list", help="Show available model profiles")
    cm_list_p.add_argument("--project", action="store_true", help="Inspect project settings instead of global")

    cm_use_p = claude_model_sub.add_parser("use", help="Switch Claude Code to a profile")
    cm_use_p.add_argument("profile", help="Profile name (e.g., deepseek-pro, aither-best, anthropic)")
    cm_use_p.add_argument("--project", action="store_true", help="Write to project settings instead of global")
    cm_use_p.add_argument("--force", action="store_true", help="Switch without waiting for live pre-flight probe")
    cm_use_p.add_argument("--bridge-url", default=None, help="Override the bridge URL for bridge profiles")
    cm_use_p.add_argument("--timeout", type=float, default=60.0, help="Pre-flight probe timeout in seconds")

    cm_status_p = claude_model_sub.add_parser("status", help="Show the active profile")
    cm_status_p.add_argument("--project", action="store_true", help="Inspect project settings instead of global")

    claude_model_sub.add_parser("restore", help="Flip back to the previously saved profile")

    cm_check_p = claude_model_sub.add_parser("check", help="Prove the active profile answers a real turn")
    cm_check_p.add_argument("--timeout", type=float, default=120.0, help="Timeout in seconds")
    cm_check_p.add_argument("--project", action="store_true", help="Check project settings instead of global")

    cm_bridge_p = claude_model_sub.add_parser("bridge", help="Manage the translation bridge")
    cm_bridge_p.add_argument("bridge_action", choices=["start", "status", "stop"], help="Bridge action")

    cm_auto_p = claude_model_sub.add_parser("auto", help="One-shot: start bridge + switch + verify")
    cm_auto_p.add_argument("profile", help="Profile name")

    cm_failover_p = claude_model_sub.add_parser("failover", help="Test current; if broken, switch to next working provider")
    cm_failover_p.add_argument("--yes", action="store_true", help="Confirm persistent failover switch")

    # Kept registered so the verb answers instead of vanishing, but the help no longer
    # promises a daemon: nothing ever implemented one (the handler was an undefined name
    # and the profile tool has no `watch`), so `watch` exits 2 and names `failover`.
    cm_watch_p = claude_model_sub.add_parser(
        "watch", help="NOT IMPLEMENTED — use `adk claude-model failover`")
    cm_watch_p.add_argument("--daemon", action="store_true",
                            help="(accepted, unused — watch is not implemented)")
    cm_watch_p.add_argument("--stop", action="store_true",
                            help="(accepted, unused — watch is not implemented)")

    # Workflow shortcuts — instant model switching by role
    claude_model_sub.add_parser("plan", help="→ Anthropic Opus 5 (architecture, design, review)")
    claude_model_sub.add_parser("code", help="→ DeepSeek Flash (fast ultracode, 1M context)")
    claude_model_sub.add_parser("reason", help="→ DeepSeek Pro (deep reasoning, 1M context)")
    claude_model_sub.add_parser("kimi", help="→ Kimi K3 (1M context, thinking always on)")
    claude_model_sub.add_parser("local", help="→ qwen3.6-27b on DGX")
    claude_model_sub.add_parser("fast", help="→ gemma4-12b for trivial tasks")

    # adk claude-account — manage multiple Claude Code logins
    claude_account_p = sub.add_parser(
        "claude-account",
        help="Manage multiple Claude Code (Anthropic) account profiles",
    )
    claude_account_sub = claude_account_p.add_subparsers(dest="claude_account_command")

    ca_save_p = claude_account_sub.add_parser("save", help="Save current Claude Code login")
    ca_save_p.add_argument("name", help="Profile name (e.g., personal, work)")
    ca_save_p.add_argument("--force", action="store_true", help="Overwrite existing profile without asking")

    claude_account_sub.add_parser("list", help="List saved profiles")

    ca_switch_p = claude_account_sub.add_parser("switch", help="Switch to a saved profile")
    ca_switch_p.add_argument("name", help="Profile name")

    claude_account_sub.add_parser("current", help="Show current profile name")

    ca_remove_p = claude_account_sub.add_parser("remove", help="Delete a saved profile")
    ca_remove_p.add_argument("name", help="Profile name")

    claude_account_sub.add_parser(
        "usage", help="Show multi-account usage and scheduling status"
    )

    # adk claude — scoped headless Claude Code subagent runner
    claude_p = sub.add_parser(
        "claude",
        help="Run scoped headless Claude Code subagents (serve/spawn/runs/kill)",
    )
    claude_sub = claude_p.add_subparsers(dest="claude_command")

    cl_serve_p = claude_sub.add_parser("serve", help="Run the subagent runner daemon")
    cl_serve_p.add_argument("--host", default="", help="Bind host (default 127.0.0.1)")
    cl_serve_p.add_argument("--port", type=int, default=0, help="Bind port (default 8365)")
    cl_serve_p.add_argument("--token", default="", help="Bearer token (default: resolved/generated)")
    cl_serve_p.add_argument("--register", action="store_true", help="Register as durable service")
    cl_serve_p.add_argument("--unregister", action="store_true", help="Unregister durable service")
    cl_serve_p.add_argument("--status", action="store_true", help="Report service status")
    cl_serve_p.add_argument("--force", action="store_true", help="Skip confirmation prompts")

    cl_spawn_p = claude_sub.add_parser("spawn", help="Spawn a scoped subagent run")
    cl_spawn_p.add_argument("--task", default="", help="Task prompt text")
    cl_spawn_p.add_argument("--task-file", default="", help="Read task prompt from file")
    cl_spawn_p.add_argument("--allow", default="", help="Comma list of allowed tools (REQUIRED)")
    cl_spawn_p.add_argument("--deny", default="", help="Comma list of disallowed tools")
    cl_spawn_p.add_argument(
        "--allow-dangerous",
        action="store_true",
        help="Lift the runner-side tool ceiling for this run (secrets, money, "
             "destructive fleet ops). Off by default; see claude_runner.ceiling_deny_rules.",
    )
    cl_spawn_p.add_argument("--model", default="", help="Model override (e.g. haiku)")
    cl_spawn_p.add_argument("--append-system-prompt", default="", help="Appended system prompt")
    cl_spawn_p.add_argument("--mcp-config", default="", help="Path to scoped MCP config JSON")
    cl_spawn_p.add_argument("--cwd", default="", help="Working directory (default: isolated workdir)")
    cl_spawn_p.add_argument("--timeout", type=int, default=0, help="Run timeout seconds (default 600)")
    cl_spawn_p.add_argument("--budget-usd", type=float, default=0, help="Max spend for this run")
    cl_spawn_p.add_argument("--account", default="", help="Saved claude-account profile for this run")
    cl_spawn_p.add_argument(
        "--resume",
        default="",
        help="Continue an existing session by id (requires --cwd, excludes --account)",
    )
    cl_spawn_p.add_argument("--goal", default="", help="Goal id to attribute this run to")
    cl_spawn_p.add_argument("--url", default="", help="Runner URL (default http://127.0.0.1:8365)")
    cl_spawn_p.add_argument("--token", default="", help="Bearer token")
    cl_spawn_p.add_argument("--no-wait", action="store_true", help="Return run_id immediately")

    cl_runs_p = claude_sub.add_parser("runs", help="List subagent runs")
    cl_runs_p.add_argument("--url", default="", help="Runner URL")
    cl_runs_p.add_argument("--token", default="", help="Bearer token")

    cl_kill_p = claude_sub.add_parser("kill", help="Cancel a run")
    cl_kill_p.add_argument("run_id", help="Run id to cancel")
    cl_kill_p.add_argument("--url", default="", help="Runner URL")
    cl_kill_p.add_argument("--token", default="", help="Bearer token")

    from adk.claude_code_doctor import add_arguments_doctor, add_arguments_setup

    add_arguments_setup(
        claude_sub.add_parser("setup", help="Install the awsh plugin + apply the awsettings preset")
    )
    add_arguments_doctor(
        claude_sub.add_parser("doctor", help="Audit Claude Code settings/hooks/MCP (CCD001-006)")
    )
    cl_hookd_p = claude_sub.add_parser(
        "hookd", help="Run hooks in-process, no spawn per hook: serve|ensure|health|convert|revert"
    )
    cl_hookd_p.add_argument("hookd_args", nargs=argparse.REMAINDER)

    # adk antigravity — Google Antigravity 2.0 / CLI integration (setup/doctor)
    ag_p = sub.add_parser(
        "antigravity",
        help="Install and audit the Google Antigravity AitherOS integration (setup/doctor)",
    )
    ag_sub = ag_p.add_subparsers(dest="antigravity_command")
    from adk.antigravity_setup import add_parsers as _add_antigravity_parsers
    _add_antigravity_parsers(ag_sub)

    # adk agent-prompt
    ap_p = sub.add_parser("agent-prompt", help="Print the setup prompt for AI coding agents")
    ap_p.add_argument("--raw", action="store_true", help="Print raw prompt without footer")
    ap_p.add_argument("--start", action="store_true",
                      help="Print the short one-prompt on-ramp instead: paste it into a coding "
                           "agent and it ends with a running agent that called a gateway tool")

    # aither connect
    connect_p = sub.add_parser("connect", help="Connect to AitherOS — detect LLMs, set up gateway, or join desktop mesh")
    connect_p.add_argument("--api-key", help="AITHER_API_KEY for cloud inference")
    connect_p.add_argument("--elysium", metavar="URL",
                           help="Connect to desktop AitherOS (e.g. http://192.168.1.10:8001)")
    connect_p.add_argument("--token", help="Node token for desktop mesh authentication")
    connect_p.add_argument("--save", action="store_true", default=True,
                           help="Save config to ~/.aither/config.json (default: true)")
    connect_p.add_argument("--no-save", action="store_false", dest="save",
                           help="Don't save config")

    # aither setup
    # adk setup-all — one command to install ALL client products (adk, shell, node, connect, +stack)
    setup_all_p = sub.add_parser(
        "setup-all", help="Install/set up all AitherOS client products (adk + shell + node + connect)")
    setup_all_p.add_argument("--only", default="",
                             help="Comma list — install ONLY these (adk,shell,node,connect,aitherzero)")
    setup_all_p.add_argument("--skip", default="",
                             help="Comma list — skip these products")
    setup_all_p.add_argument("--with-stack", dest="with_stack", default="", metavar="PROFILE",
                             help="Also deploy the AitherZero stack via `adk setup --stack` (e.g. core, full)")
    setup_all_p.add_argument("--dev", action="store_true",
                             help="Editable install of awdk from the local checkout (pip -e)")
    setup_all_p.add_argument("--dry-run", dest="dry_run", action="store_true",
                             help="Print the install plan without doing anything")
    setup_all_p.add_argument("--strict", action="store_true",
                             help="Abort on the first failed product (default: best-effort, continue)")
    setup_all_p.add_argument("--yes", "--non-interactive", dest="yes", action="store_true",
                             help="Non-interactive")

    setup_p = sub.add_parser("setup", help="Interactive GPU setup wizard (vLLM/llama.cpp) + optional AitherOS stack")
    setup_p.add_argument("shortcut", nargs="?", default=None,
                         help="Quick setup: 'nemotron' (--tier lite), 'llamacpp' / 'local' / 'endpoint' (native local orchestrator, no Docker)")
    setup_p.add_argument("--mode", choices=["auto", "cloud", "hybrid"],
                         default="auto",
                         help="Setup mode: auto (detect GPU), cloud (cloud-only, no GPU), hybrid (local + cloud reasoning)")
    setup_p.add_argument("--tier", choices=["nano", "lite", "standard", "standard-tq4", "full", "hybrid", "hybrid-tq4", "llamacpp"],
                         help="Force a specific tier (default: auto-detect from GPU). 'llamacpp' = native local Nemotron-Orchestrator-8B for endpoints (Windows/macOS/Linux, no Docker)")
    setup_p.add_argument("--backend", choices=["vllm", "llamacpp"], default=None,
                         help="Backend engine override (default inferred from --tier)")
    setup_p.add_argument("--llamacpp-quant", default=None,
                         help="llama.cpp GGUF quant (e.g. Q4_K_M, Q5_K_M, Q8_0). Default: auto-pick from VRAM/RAM")
    setup_p.add_argument("--llamacpp-port", type=int, default=None,
                         help="llama.cpp server port (default: 8209)")
    setup_p.add_argument("--no-service", action="store_true",
                         help="llama.cpp: skip installing system service (systemd/launchd/scheduled task)")
    setup_p.add_argument("--reasoning-api", choices=["anthropic", "openai", "deepseek", "gateway"],
                         help="Cloud API for reasoning (effort 7+) — hybrid mode")
    setup_p.add_argument("--reasoning-model", default="",
                         help="Specific model for reasoning backend")
    setup_p.add_argument("--dgx-spark", metavar="URL",
                         help="DGX Spark / remote vLLM URL (e.g. http://192.168.0.33:8000)")
    setup_p.add_argument("--stack", choices=["minimal", "core", "full", "headless", "gpu", "agents"],
                         help="Also deploy AitherOS services via AitherZero")
    setup_p.add_argument("--dry-run", action="store_true",
                         help="Show what would happen without making changes")
    setup_p.add_argument("--non-interactive", action="store_true",
                         help="No prompts — auto-accept defaults (for CI/automation)")
    setup_p.add_argument("--hf-token", default="",
                         help="HuggingFace token for gated models")
    setup_p.add_argument("--api-key", help="AITHER_API_KEY for cloud + stack deployment")
    setup_p.add_argument("--output", default="docker-compose.vllm.yml",
                         help="Output compose file path (default: docker-compose.vllm.yml)")
    setup_p.add_argument("--force", action="store_true",
                         help="Start new containers even if inference is already running")

    # aither ui — swappable agent web UI packs
    ui_p = sub.add_parser("ui", help="Manage the agent's web UI pack (ls / set / path)")
    ui_sub = ui_p.add_subparsers(dest="ui_command")
    ui_sub.add_parser("ls", help="List available UI packs (marks the selected one)")
    ui_set_p = ui_sub.add_parser("set", help="Select a UI pack (persists to ~/.aither/config.json)")
    ui_set_p.add_argument("name", help="Pack name (e.g. console, minimal, llamacpp)")
    ui_sub.add_parser("path", help="Show the selected pack + drop-in dir + whether it resolves")

    # aither agents — discover agents in the mesh
    _register_agents_parser(sub)

    # adk agent — run/manage host-tier agent loops
    agent_p = sub.add_parser("agent", help="Run/manage host-tier agent loops (run, list, status, stop)")
    agent_sub = agent_p.add_subparsers(dest="agent_command")

    # adk agent run <name>
    agent_run_p = agent_sub.add_parser("run", help="Start a host-tier agent loop")
    agent_run_p.add_argument("name", help="Agent name (e.g. watch, monitor)")
    agent_run_p.add_argument("--daemon-url", default="http://127.0.0.1:8362",
                             help="Harness daemon URL (default: http://127.0.0.1:8362)")
    agent_run_p.add_argument("--token", help="Bearer token for daemon (or $AITHER_HARNESS_TOKEN)")
    agent_run_p.add_argument("--room", default="main", help="Room name (default: main)")
    agent_run_p.add_argument("--interval", type=float, default=5.0,
                             help="Loop interval in seconds (default: 5.0)")
    agent_run_p.add_argument("--foreground", action="store_true",
                             help="Block terminal (default: detach)")

    # adk agent list
    agent_sub.add_parser("list", help="List running agent loops")

    # adk agent status
    agent_status_p = agent_sub.add_parser("status", help="Show status of an agent loop")
    agent_status_p.add_argument("name", help="Agent name")

    # adk agent stop
    agent_stop_p = agent_sub.add_parser("stop", help="Stop a running agent loop")
    agent_stop_p.add_argument("name", help="Agent name")

    # adk agent bind|swap-brain|backend|managed <verb> -- Genesis /v1/agent binding + managed twin
    from adk.agent_binding_client import add_parsers as _add_binding_parsers
    _add_binding_parsers(agent_sub)

    # aither chat — chat with a mesh agent by name (responds on its own inference)
    chat_p = sub.add_parser("chat", help="Chat with a mesh agent by name (adk chat <agent> [msg])")
    chat_p.add_argument("agent", help="Agent name from `adk agents ls`")
    chat_p.add_argument("message", nargs="?", help="Message (omit for an interactive loop)")
    chat_p.add_argument("--refresh", action="store_true", help="Force cloud mesh refresh instead of local agents.json fast-path")

    # adk invoke — command & control: run a TOOL on a mesh agent over signed A2A
    invoke_p = sub.add_parser(
        "invoke", help="Invoke a tool on a mesh agent over signed A2A (adk invoke <agent> <skill>)")
    invoke_p.add_argument("agent", help="Agent name from `adk agents ls`")
    invoke_p.add_argument("skill", help="Tool/skill name to invoke on the remote agent")
    invoke_p.add_argument("--arg", action="append", metavar="k=v",
                          help="Tool argument (repeatable); value is JSON-parsed when possible")
    invoke_p.add_argument("--as-agent", dest="as_agent",
                          help="Name to sign as (keypair ~/.aither/agent_key.<name>.pem)")

    # aither aeon
    aeon_p = sub.add_parser("aeon", help="Multi-agent group chat")
    aeon_p.add_argument("-p", "--preset", help="Preset: balanced, creative, technical, security, minimal, duo_code, research")
    aeon_p.add_argument("-a", "--agents", help="Comma-separated agent names (e.g. demiurge,athena)")
    aeon_p.add_argument("-r", "--rounds", type=int, default=1, help="Discussion rounds per message (default: 1)")
    aeon_p.add_argument("--no-synthesize", action="store_true", help="Skip orchestrator synthesis")

    # adk create-app — scaffold a full awkit workspace app
    ca_p = sub.add_parser("create-app",
                          help="Scaffold a awkit workspace app")
    ca_p.add_argument("name", help="App name (e.g. 'ACME Assistant')")
    ca_p.add_argument("-o", "--output", help="Output directory (default: ./<slug>)")
    ca_p.add_argument("--company", default="", help="Company name")
    ca_p.add_argument("--industry", default="general", help="Industry vertical")
    ca_p.add_argument("--description", default="", help="What this app does")
    ca_p.add_argument("--subdomain", default="", help="URL slug (auto-derived from name)")
    ca_p.add_argument("--color", default="#6366f1", help="Primary brand color")
    ca_p.add_argument("--template", default="default",
                      choices=["default", "basic", "advanced", "custom"],
                      help="Base template (default: default)")
    ca_p.add_argument(
        "--llm-provider",
        dest="llm_provider",
        default="aitheros",
        choices=[
            "aitheros", "portal", "gateway", "deepseek", "openai", "anthropic",
            "gemini", "openrouter", "moonshot", "google-ai-plan", "local-bridge",
        ],
        help="LLM provider (default: aitheros)",
    )
    ca_p.add_argument("--force", action="store_true", help="Overwrite existing directory")

    # aither deploy — component deployment OR agent deployment
    deploy_p = sub.add_parser("deploy", help="Deploy AitherOS components or agents")
    deploy_sub = deploy_p.add_subparsers(dest="component")

    # aither deploy vllm
    d_vllm = deploy_sub.add_parser("vllm", help="Deploy vLLM containers directly (use 'adk setup' for guided wizard)")
    d_vllm.add_argument("--tier", choices=["nano", "lite", "standard", "full"],
                        help="Force a specific tier (default: auto-detect)")
    d_vllm.add_argument("--hf-token", default="", help="HuggingFace token for gated models")
    d_vllm.add_argument("--dry-run", action="store_true", help="Show what would happen")

    # aither deploy node
    d_node = deploy_sub.add_parser(
        "node",
        help="Deploy agent node (default: ADK-native lightweight; --genesis for full stack)",
    )
    d_node.add_argument("--genesis", action="store_true",
                         help="Use full Genesis stack (14+ containers) instead of ADK-native (2 containers)")
    d_node.add_argument("--gpu", action="store_true", help="Enable GPU-accelerated vLLM")
    d_node.add_argument("--dashboard", action="store_true", help="Enable workspace dashboard (port 3000)")
    d_node.add_argument("--mesh", action="store_true", help="Enable mesh networking (Genesis mode only)")
    d_node.add_argument("--memory", action="store_true", help="Enable persistent vector memory (Spirit)")
    d_node.add_argument("--addons", help="Comma-separated addon IDs to co-deploy (e.g. qdrant,knowledge-rag)")
    d_node.add_argument("--tag", default="latest", help="Docker image tag (default: latest)")
    d_node.add_argument("--api-key", help="AITHER_API_KEY (or set env var)")
    d_node.add_argument("--dry-run", action="store_true", help="Show what would happen")
    d_node.add_argument("--sovereign", action="store_true",
                         help="Register with Aitherium hub after deployment (federation)")
    d_node.add_argument("--hub", default="https://api.aitherium.com",
                         help="Hub URL for federation (default: api.aitherium.com)")
    d_node.add_argument("--tenant", help="Tenant slug for federation registration")
    d_node.add_argument("--federate", action="store_true",
                         help="Also start AitherFederate (port 8094) — agent-fleet "
                              "registration, product-catalog sync, and knowledge "
                              "ingestion routing to api.aitherium.com. Requires "
                              "--portal-token or AITHER_PORTAL_TOKEN.")
    d_node.add_argument("--portal-token", help="AITHER_PORTAL_TOKEN for --federate (or set env var)")

    # aither deploy core
    d_core = deploy_sub.add_parser("core", help="Core services (Node, Pulse, Watch, Genesis, Veil)")
    d_core.add_argument("--addons", help="Comma-separated addon IDs to co-deploy")
    d_core.add_argument("--tag", default="latest", help="Docker image tag (default: latest)")
    d_core.add_argument("--api-key", help="AITHER_API_KEY (or set env var)")
    d_core.add_argument("--dry-run", action="store_true", help="Show what would happen")

    # aither deploy full
    d_full = deploy_sub.add_parser("full", help="Full AitherOS stack (~31 containers)")
    d_full.add_argument("--profile", default="chat-agents",
                        choices=["chat-minimal", "chat-full", "chat-agents"],
                        help="Docker Compose profile (default: chat-agents)")
    d_full.add_argument("--addons", help="Comma-separated addon IDs to co-deploy")
    d_full.add_argument("--tag", default="latest", help="Docker image tag (default: latest)")
    d_full.add_argument("--api-key", help="AITHER_API_KEY (or set env var)")
    d_full.add_argument("--dry-run", action="store_true", help="Show what would happen")

    # aither deploy fleet-refresh
    d_fleet = deploy_sub.add_parser(
        "fleet-refresh",
        help="Rebuild all lib-baking Python images + safe rolling recreate of the running fleet")
    d_fleet.add_argument("--build-only", action="store_true", help="Rebuild images only")
    d_fleet.add_argument("--recreate-only", action="store_true", help="Recreate from existing images")
    d_fleet.add_argument("--dry-run", action="store_true", help="Print the target list, do nothing")

    # aither deploy addons
    d_addons = deploy_sub.add_parser("addons", help="Deploy self-hosted addon services")
    d_addons.add_argument("addon_ids", nargs="*", help="Addon IDs (default: all available)")
    d_addons.add_argument("--list", dest="list_addons", action="store_true",
                          help="List available addons without deploying")
    d_addons.add_argument("--tag", default="latest", help="Docker image tag (default: latest)")
    d_addons.add_argument("--api-key", help="AITHER_API_KEY (or set env var)")
    d_addons.add_argument("--dry-run", action="store_true", help="Show what would happen")
    d_addons.add_argument("--sovereign", action="store_true",
                          help="Register with federation hub after deployment")
    d_addons.add_argument("--hub", default="https://api.aitherium.com",
                          help="Hub URL for federation")
    d_addons.add_argument("--tenant", help="Tenant slug for federation registration")

    # aither deploy connect
    d_connect = deploy_sub.add_parser("connect", help="Awconnect browser extension")
    d_connect.add_argument("--api-key", help="AITHER_API_KEY (or set env var)")
    d_connect.add_argument("--dry-run", action="store_true", help="Show what would happen")

    # aither deploy desktop
    d_desktop = deploy_sub.add_parser(
        "desktop",
        help="Install or update the Aither app (latest verified release, as the setup page)")
    d_desktop.add_argument("--tenant", help="Workspace label (acme -> acme.aitherium.com); "
                                            "default: the signed-in account's workspace")
    d_desktop.add_argument("--force", action="store_true",
                           help="Reinstall even when Desk is already the latest")
    d_desktop.add_argument("--no-start", action="store_true", help="Do not start Desk")
    d_desktop.add_argument("--api-key", help=argparse.SUPPRESS)  # accepted, unused
    d_desktop.add_argument("--dry-run", action="store_true", help="Show what would happen")

    # aither deploy grid
    d_grid = deploy_sub.add_parser(
        "grid",
        help="Deploy grid distributed stack (GPU + Mac + cluster)",
    )
    d_grid.add_argument("--mac-host", help="Mac Mini IP for llama.cpp reasoning")
    d_grid.add_argument("--cluster-nodes", help="JSON array of cluster node IPs")
    d_grid.add_argument("--hf-token", default="", help="HuggingFace token for gated models")
    d_grid.add_argument("--skip-health", action="store_true",
                           help="Skip remote node health checks")
    d_grid.add_argument("--dry-run", action="store_true", help="Show what would happen")

    # aither deploy stop <component>
    d_stop = deploy_sub.add_parser("stop", help="Stop a running deployment")
    d_stop.add_argument("stop_target", nargs="?",
                        help="Component to stop: vllm, node, core, full, all")

    # aither deploy agent — download + configure + start a tenant agent, OR upload to gateway
    d_agent = deploy_sub.add_parser("agent", help="Deploy a tenant agent to this machine (or upload to gateway)")
    d_agent.add_argument("name", nargs="?", help="Agent name/slug (e.g. my-agent)")
    d_agent.add_argument("-d", "--directory", help="Project directory (default: .)")
    d_agent.add_argument("--api-key", help="AITHER_API_KEY")
    d_agent.add_argument("--gateway", help="Gateway URL (default: gateway.aitherium.com)")
    d_agent.add_argument("--capabilities", help="Comma-separated capabilities")
    d_agent.add_argument("--description", help="Agent description")
    d_agent.add_argument("--version", help="Agent version")
    d_agent.add_argument("--target", choices=["gateway", "docker", "kubernetes", "systemd", "cloud-gpu"],
                          default="gateway", help="Deploy target (default: gateway)")
    d_agent.add_argument("--strategy", choices=["rolling", "blue-green", "canary", "recreate"],
                          default="rolling", help="Deployment strategy (for container targets)")
    d_agent.add_argument("--tenant", help="Tenant slug — triggers download+run mode (e.g. acme-consulting)")
    d_agent.add_argument("--inference", choices=["local", "cloud", "hybrid"],
                          help="Inference mode for this endpoint")
    d_agent.add_argument("--from", dest="from_url", help="Direct download URL for the agent package")
    d_agent.add_argument("--port", type=int, help="Host/container port for --target docker (default: 8080)")
    d_agent.add_argument("--dry-run", action="store_true", help="Show what would happen without executing")

    # adk workspace — manage dev workspaces on AitherOS tunnel
    ssh_p = sub.add_parser(
        "ssh", help="Open a remote terminal into a prod/dev environment via the tunnel")
    ssh_p.add_argument("container", nargs="?", default=None,
                       help="Dev-workspace container to attach to (optional)")
    ssh_p.add_argument("--container", dest="container_opt", default=None,
                       help="Dev-workspace container (alternative to positional)")
    ssh_p.add_argument("--tunnel-url", default="tunnel.aitherium.com",
                       help="Tunnel host (default: tunnel.aitherium.com)")

    sshcert_p = sub.add_parser(
        "ssh-cert",
        help="Fetch a short-lived SSH certificate from the AitherCert SSH CA (GitHub org SSH)")
    sshcert_p.add_argument("--github-user", dest="github_user", default=None,
                           help="GitHub login the cert is bound to")
    sshcert_p.add_argument("--key", default=None,
                           help="Public key to certify (default: ~/.ssh/id_ed25519.pub)")
    sshcert_p.add_argument("--ttl-hours", dest="ttl_hours", type=int, default=24,
                           help="Certificate lifetime in hours, max 168 (default: 24)")
    sshcert_p.add_argument("--cert-url", dest="cert_url", default=None,
                           help="AitherCert base URL (default: $AITHER_CERT_URL or https://localhost:8113)")

    ws_p = sub.add_parser("workspace", help="Manage dev workspaces on AitherOS tunnel")
    ws_sub = ws_p.add_subparsers(dest="ws_command")

    ws_create = ws_sub.add_parser("create", help="Create a cloud dev workspace")
    ws_create.add_argument("--scope", default="fullstack",
                           help="Scope template: fullstack, veil, portal, frontend, backend, node, etc.")
    ws_create.add_argument("--tunnel-url", default="https://tunnel.aitherium.com",
                           help="Tunnel URL (default: tunnel.aitherium.com)")

    ws_bundle = ws_sub.add_parser("bundle", help="Download a dev workspace bundle (docker-compose + WireGuard)")
    ws_bundle.add_argument("--scope", default="fullstack",
                           help="Scope template")
    ws_bundle.add_argument("-o", "--output", default="aitheros-devws.zip",
                           help="Output zip file path")
    ws_bundle.add_argument("--tunnel-url", default="https://tunnel.aitherium.com",
                           help="Tunnel URL")

    ws_list = ws_sub.add_parser("list", help="List your active workspaces")
    ws_list.add_argument("--tunnel-url", default="https://tunnel.aitherium.com",
                         help="Tunnel URL")

    ws_submit = ws_sub.add_parser("submit", help="Submit changes from workspace (commit + PR)")
    ws_submit.add_argument("message", help="Commit message")
    ws_submit.add_argument("--workspace", help="Workspace container name (auto-detected if in one)")
    ws_submit.add_argument("--tunnel-url", default="https://tunnel.aitherium.com",
                           help="Tunnel URL")

    ws_sub.add_parser("scopes", help="List available scope templates")

    # aither onboard — interactive onboarding wizard
    onboard_p = sub.add_parser("onboard", help="Interactive onboarding — detect, configure, integrate")
    onboard_p.add_argument("--api-key", help="AITHER_API_KEY")
    onboard_p.add_argument("--tenant", help="Tenant slug to associate this node with")
    onboard_p.add_argument("--agent", help="Register a running agent with the portal fleet")
    onboard_p.add_argument("--non-interactive", action="store_true", help="Skip prompts, use defaults")
    onboard_p.add_argument("--quick", action="store_true",
                           help="One-command: auto-run inference, install default pack, enroll")
    onboard_p.add_argument("--pack", default="openclaw", help="Pack to install (default: openclaw)")
    onboard_p.add_argument("--webgpu", action="store_true",
        help="Self-bootstrap onto in-browser WebGPU inference (no server model — the GUI runs the model on the user's GPU)")
    onboard_p.add_argument("--discord", action="store_true",
        help="Automated onboarding: deploy your agent as a Discord bot (validate token live, print invite link, verify identity/tools, optional --run)")
    onboard_p.add_argument("--identity", default=None,
        help="Agent identity for the Discord bot (default: $ADK_AGENT or 'aither')")
    onboard_p.add_argument("--token", default=None,
        help="Discord bot token (or set DISCORD_BOT_TOKEN)")
    onboard_p.add_argument("--tools-module", default=None,
        help="optional module path whose @tool tools register (e.g. pack.tools.shop)")
    onboard_p.add_argument("--run", action="store_true",
        help="launch the Discord bot after onboarding (stays connected)")
    onboard_p.add_argument("--skip-pack-install", action="store_true",
        help="don't `adk install` the --pack (assume it's already installed)")
    onboard_p.add_argument("--bot", action="store_true",
        help="Self-setup wizard for Gemini-style (AitherGem) or OpenAI-style (AitherGPT) bots (supports awzeal/zero-libc)")
    onboard_p.add_argument("--gemini-bot", action="store_true",
        help="Shortcut for --bot --style gemini (AitherGem)")
    onboard_p.add_argument("--openai-bot", action="store_true",
        help="Shortcut for --bot --style openai (AitherGPT)")
    onboard_p.add_argument("--style", choices=("gemini", "openai"), default=None,
        help="Bot style with --bot: gemini or openai")
    onboard_p.add_argument("--name", default=None,
        help="Bot display name or id (with --bot)")
    onboard_p.add_argument("--dir", dest="bot_dir", default=None,
        help="Target directory for --bot")
    onboard_p.add_argument(
        "--backend",
        choices=("auto", "aither", "gemini", "openai", "llamacpp", "vllm", "mock", "awzeal", "zero-libc"),
        default=None,
        help="Bot LLM backend (with --bot; includes awzeal and zero-libc)",
    )
    onboard_p.add_argument("--model", default=None,
        help="Bot model override (with --bot)")
    onboard_p.add_argument("--instructions", default=None,
        help="System instructions / system_instruction (with --bot)")
    onboard_p.add_argument("--description", default="",
        help="Bot description (with --bot)")
    onboard_p.add_argument("--provider-key", default=None,
        help="BYOK provider API key (stored only in ~/.aither/provider_keys.json, never bot.yaml)")
    onboard_p.add_argument("--model-sha256", default=None,
        help="Expected SHA-256 hex digest for local/awzeal/zero-libc model weights")
    onboard_p.add_argument("--shared-ro-mmap", action="store_true",
        help="Enable shared read-only weight mmap (D5_shared_ro) for awzeal/zero-libc")
    onboard_p.add_argument(
        "--target-surface",
        choices=("standard", "awnix", "awzeal"),
        default="standard",
        help="Deployment target surface for --bot",
    )
    onboard_p.add_argument("--overwrite", action="store_true",
        help="Overwrite existing files in --dir when scaffolding with --bot")
    onboard_p.add_argument("--bot-dir", dest="bot_dir", default=None,
        help="Declarative bot directory (bot.yaml) for --discord")
    onboard_p.add_argument("--dry-run", action="store_true",
        help="Validate and build invite/config offline without live network calls (for --discord)")

    # adk bot — declarative Gemini-style / OpenAI-style bots
    bot_p = sub.add_parser(
        "bot",
        help="Scaffold, validate, dev-serve, chat, verify (awseal.json), and deploy (awzeal/zero-libc, awrun confinement) Gemini/OpenAI bots",
    )
    bot_sub = bot_p.add_subparsers(dest="verb")
    _bot_styles = ("gemini", "openai")
    _bot_backends = (
        "auto", "aither", "gemini", "openai", "llamacpp", "vllm", "mock", "awzeal", "zero-libc"
    )
    _bot_surfaces = ("standard", "awnix", "awzeal")

    bot_new_p = bot_sub.add_parser(
        "new",
        help="Scaffold a new Gemini-style or OpenAI-style bot (supports awzeal/zero-libc)",
    )
    bot_new_p.add_argument("name", help="Bot display name or id")
    bot_new_p.add_argument("--style", choices=_bot_styles, default="gemini")
    bot_new_p.add_argument("--dir", dest="target_dir", default=None, help="Output directory")
    bot_new_p.add_argument("--backend", choices=_bot_backends, default="auto")
    bot_new_p.add_argument("--model", default=None)
    bot_new_p.add_argument("--instructions", default=None)
    bot_new_p.add_argument("--description", default="")
    bot_new_p.add_argument("--model-sha256", dest="model_sha256", default=None)
    bot_new_p.add_argument("--shared-ro-mmap", dest="shared_ro_mmap", action="store_true")
    bot_new_p.add_argument("--target-surface", dest="target_surface", choices=_bot_surfaces, default="standard")
    bot_new_p.add_argument("--overwrite", action="store_true")

    bot_val_p = bot_sub.add_parser("validate", help="Static zero-execution BOT001-BOT008 validation")
    bot_val_p.add_argument("bot_dir", nargs="?", default=".")
    bot_val_p.add_argument("--allow-local-action-urls", action="store_true")
    bot_val_p.add_argument("--json", action="store_true", dest="as_json")

    bot_dev_p = bot_sub.add_parser("dev", help="Serve the bot locally with Playground UI")
    bot_dev_p.add_argument("bot_dir", nargs="?", default=".")
    bot_dev_p.add_argument("--host", default="127.0.0.1")
    bot_dev_p.add_argument("--port", type=int, default=8095)
    bot_dev_p.add_argument("--backend", default=None)
    bot_dev_p.add_argument("--allow-local-actions", action="store_true")

    bot_chat_p = bot_sub.add_parser("chat", help="Send a single prompt to a bot directory")
    bot_chat_p.add_argument("bot_dir", nargs="?", default=".")
    bot_chat_p.add_argument("-m", "--message", required=True)
    bot_chat_p.add_argument("--backend", default=None)
    bot_chat_p.add_argument("--allow-local-actions", action="store_true")
    bot_chat_p.add_argument("--json", action="store_true", dest="as_json")

    bot_ver_p = bot_sub.add_parser(
        "verify",
        help="Verify an awseal.json signed bot bundle (fail-closed)",
    )
    bot_ver_p.add_argument("bot_dir", nargs="?", default=".")
    bot_ver_p.add_argument("--key", default=None, help="Expected 64-hex Ed25519 publisher key")
    bot_ver_p.add_argument("--json", action="store_true", dest="as_json")

    bot_dep_p = bot_sub.add_parser(
        "deploy",
        help="Package or deploy a bot (local|discord|fleet|awrun confinement & awseal.json)",
    )
    bot_dep_p.add_argument("bot_dir", nargs="?", default=".")
    bot_dep_p.add_argument("--target", choices=("local", "discord", "fleet", "awrun"), default="local")
    bot_dep_p.add_argument("--out", dest="out_dir", default=None)
    bot_dep_p.add_argument("--port", type=int, default=8095)
    bot_dep_p.add_argument("--fleet-url", default="")
    bot_dep_p.add_argument("--token", default="")
    bot_dep_p.add_argument("--discord-token", default="")
    bot_dep_p.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    bot_dep_p.add_argument("--no-dry-run", dest="dry_run", action="store_false")
    bot_dep_p.add_argument("--allow-local-action-urls", action="store_true")
    bot_dep_p.add_argument("--json", action="store_true", dest="as_json")

    # adk enroll — register workstation with control plane
    enroll_p = sub.add_parser("enroll", help="Register this workstation with the control plane")
    enroll_p.add_argument("--portal", help="Portal URL (default: api.aitherium.com)")
    enroll_p.add_argument("--genesis", help="Genesis URL (default: localhost:8001)")
    enroll_p.add_argument("--no-heartbeat", action="store_true", help="Skip background heartbeat")
    enroll_p.add_argument("--force", action="store_true", help="Re-enroll even if already registered")
    enroll_p.add_argument(
        "--invite", default=None, metavar="CODE",
        help="Onboarding invite code (ABCDE-23456) or link token: join the "
             "organisation's device mesh with the invited role and enroll this device "
             "under it before registering the node")
    enroll_p.add_argument(
        "--yes", action="store_true",
        help="With --invite: skip the confirmation that names the organisation "
             "(unattended runs)")
    enroll_p.add_argument("--label", default=None,
                          help="Name for this device under --invite (default: hostname)")
    enroll_p.add_argument(
        "--inference-url", default="auto",
        help="Local inference base URL to advertise (e.g. http://127.0.0.1:8080). "
             "'auto' probes $BONSAI_PORT/8080, 8099 (llama-server), 8090 (awnode), "
             "8120 (vLLM) in that order")
    enroll_p.add_argument(
        "--node-class", choices=["phone", "laptop", "desktop", "deck", "spark", "sovereign"],
        default=None,
        help="What this device is (default: detected from the hardware)")
    enroll_p.add_argument(
        "--no-autostart", action="store_true",
        help="Do not install the per-user heartbeat autostart (python -m adk.node_beat); "
             "the machine then reads offline once this command exits")
    enroll_p.add_argument(
        "--no-link", action="store_true",
        help="Do not hold the outbound reverse link to the tunnel. WireGuard "
             "stays the default where `wg` exists; without either transport the "
             "device is enrolled but not reachable from your browser")

    # adk rc — remote control: enrol this machine and hold the link so its
    # sessions are reachable from a phone. ONE paste-able command, no new URL.
    rc_p = sub.add_parser(
        "rc",
        help="Remote control: enrol this machine and hold the link so its "
             "sessions are reachable from your phone (supports status, off, --name)")
    rc_p.add_argument(
        "--name", default=None,
        help="Custom instance slug (e.g. dev-box)")
    rc_p.add_argument(
        "--node-class", choices=["phone", "laptop", "desktop", "deck", "spark", "sovereign"],
        default=None,
        help="What this device is (default: detected from the hardware)")
    rc_p.add_argument(
        "--harness-url",
        help="Local session daemon to advertise (default: http://127.0.0.1:8362)")
    rc_p.add_argument(
        "--token-ttl-days", type=int, default=30,
        help="Lifetime of the per-node scoped harness token (default: 30)")
    rc_p.add_argument(
        "--api-key", help="Sign in non-interactively before enrolling")
    rc_p.add_argument(
        "--once", action="store_true",
        help="Enrol, start the link and exit instead of holding the foreground")
    rc_p.add_argument(
        "--runtime-tier",
        choices=("standard", "zero-libc", "awzeal"),
        default=None,
        help="Runtime TCB posture advertised on hello (standard|zero-libc|awzeal)")
    rc_p.add_argument(
        "--zero-libc",
        action="store_true",
        default=None,
        help="Advertise zero-libc minimal-TCB posture")
    rc_sub = rc_p.add_subparsers(dest="rc_command")
    rc_status_p = rc_sub.add_parser("status", help="Show Remote Control status (--json)")
    rc_status_p.add_argument("--json", action="store_true", help="Print JSON status")
    rc_status_p.add_argument(
        "--harness-url",
        default=argparse.SUPPRESS,
        help="Local session daemon URL",
    )
    rc_off_p = rc_sub.add_parser("off", help="Stop Remote Control and clear persisted state")
    rc_off_p.add_argument(
        "--harness-url",
        default=argparse.SUPPRESS,
        help="Local session daemon URL",
    )

    # adk devices — the devices enrolled in your workspace (one registry)
    devices_p = sub.add_parser(
        "devices",
        help="List, add, inspect and remove the devices enrolled in your workspace")
    devices_sub = devices_p.add_subparsers(dest="devices_command")
    devices_list_p = devices_sub.add_parser("list", help="List enrolled devices")
    devices_list_p.add_argument("--json", action="store_true", help="Print the raw response")
    devices_add_p = devices_sub.add_parser(
        "add", help="Add a device: mint a pairing code, show it with a QR, wait for it (or --adb for zero-touch Android)")
    devices_add_p.add_argument("--no-wait", action="store_true",
                               help="Print the code and exit instead of waiting")
    devices_add_p.add_argument("--timeout", type=float, default=None,
                               help="Seconds to wait (default: the code's lifetime)")
    devices_add_p.add_argument("--adb", action="store_true",
                               help="Zero-touch provision USB/network-ADB Android phones & TV boxes (PhoneBorg-inspired)")
    devices_add_p.add_argument("--serial", default=None,
                               help="Target a specific ADB device serial (with --adb)")
    devices_add_p.add_argument("--binary", default=None,
                               help="Path to aarch64 runtime binary to push to /data/local/tmp/aither-node (with --adb)")
    devices_add_p.add_argument("--dry-run", action="store_true",
                               help="Print ADB provisioning plan without pushing files (with --adb)")
    devices_status_p = devices_sub.add_parser(
        "status", help="Show one device (default: this one)")
    devices_status_p.add_argument("node_id", nargs="?", help="Node id (default: this device)")
    devices_status_p.add_argument("--json", action="store_true", help="Print the raw response")
    devices_rename_p = devices_sub.add_parser(
        "rename", help="Name a device (shown instead of its hostname; \"\" clears)")
    devices_rename_p.add_argument("node_id", help="Node id (see: adk devices list)")
    devices_rename_p.add_argument("display_name", help="The new name, e.g. \"David's Fold\"")
    devices_rm_p = devices_sub.add_parser("rm", help="Remove a device from the workspace")
    devices_rm_p.add_argument("node_id", help="Node id to remove")
    devices_cmd_p = devices_sub.add_parser(
        "command", help="Send a device one signed, audited command (the Control channel)")
    devices_cmd_p.add_argument("node_id", help="Node id")
    devices_cmd_p.add_argument("verb", help="e.g. collect-diagnostics, upgrade, restart-lane")
    devices_cmd_p.add_argument("--arg", action="append", default=[], help="key=value, repeatable")
    devices_cmd_p.add_argument("--wait", action="store_true",
                               help="Wait for the device's signed result in the command log")
    devices_cmd_p.add_argument("--timeout", type=float, default=300.0)
    devices_cmd_p.add_argument("--json", action="store_true")
    devices_log_p = devices_sub.add_parser(
        "command-log", help="The commands sent to a device and what each reported")
    devices_log_p.add_argument("node_id", help="Node id")
    devices_log_p.add_argument("--json", action="store_true")

    # adk operator — your workspace's Aither Operator (same policy + audit as Aither Control)
    from adk.operator_cli import add_parser as _add_operator_parser
    _add_operator_parser(sub)

    # aither host — one command: serve a self-hosted agent + connect it to your fleet
    host_p = sub.add_parser(
        "host",
        help="Host a self-hosted agent (your model key) + connect it to your fleet — one command",
    )
    host_p.add_argument("--provider", help="Model provider: aither (local spine, default)/"
                        "openai/anthropic/deepseek (prompted if omitted)")
    host_p.add_argument("--model", help="Model name (default: the provider's default)")
    host_p.add_argument("--name", help="Fleet label for this agent (default: <hostname>-adk)")
    host_p.add_argument("--identity", default="aither", help="Agent identity to load (default: aither)")
    host_p.add_argument("--port", type=int, default=8080, help="Local port for aither-serve (default: 8080)")
    host_p.add_argument("--approve", help="Comma-list of tools that pause for approval, or '*' (default: file_write,shell_exec,shell)")
    host_p.add_argument("--token", help="Control-plane token for registration (else 'adk login' / $AITHER_PORTAL_TOKEN)")
    host_p.add_argument("--auth-token", help="Callback bearer the control plane presents back to your agent (minted if omitted)")
    host_p.add_argument("--portal", default=_control_plane(), help="Control-plane base URL")
    host_p.add_argument("--login-url", help="Device-flow login base URL (default: --portal, then "
        "api.aitherium.com)")
    host_p.add_argument("--register-url", help="Full fleet-register URL (overrides --portal; e.g. http://localhost:8001/v1/agent/fleet/register)")
    host_p.add_argument("--no-register", action="store_true", help="Run locally only — no tunnel, no fleet registration")
    host_p.add_argument("--dry-run", action="store_true", help="Show what would happen without starting anything")

    # adk integrate — connect external tools
    integrate_p = sub.add_parser("integrate", help="Connect external tools (GrokBot, Hermes, OpenClaw, etc.)")
    integrate_p.add_argument("target", nargs="?", default="list",
                             help="Integration target: grokbot, hermes, openclaw, list")
    integrate_p.add_argument("--mode", choices=["local", "cloud", "hybrid", "auto"],
                             help="Integration mode (default: auto-detect)")
    integrate_p.add_argument("--provider", help="Model provider (GrokBot: xai, deepseek, google, google-ai-ultra, aitherium, etc.)")
    integrate_p.add_argument("--workspace", help="Starter workspace directory (GrokBot, default: /workspace/aither-grokbot)")
    integrate_p.add_argument("--no-daemons", action="store_true", help="Do not start local :8362 harness daemon (GrokBot)")
    integrate_p.add_argument("--no-autostart", action="store_true", help="Skip writing ~/.config/autostart desktop entries (GrokBot)")
    integrate_p.add_argument("--api-key", help="AITHER_API_KEY for cloud mode")
    integrate_p.add_argument("--base-url", help="Override OpenAI-compatible model endpoint URL (Hermes)")
    integrate_p.add_argument("--model", help="Override default model name (Hermes, default: aitherzeal-35b)")
    integrate_p.add_argument("--mcp-url", help="Override AitherOS MCP server URL (Hermes)")
    integrate_p.add_argument("--hermes-dir", help="Path to Hermes config directory (default: ~/.hermes)")
    integrate_p.add_argument("--skills-src", help="Path to awskills directory to sync into Hermes")
    integrate_p.add_argument("--no-model", action="store_true", help="Do not modify Hermes model config")
    integrate_p.add_argument("--no-skills", action="store_true", help="Skip syncing awskills into Hermes")
    integrate_p.add_argument("--dry-run", action="store_true",
                             help="Show config without writing")
    integrate_p.add_argument("--force", action="store_true",
                             help="Overwrite existing integration config")
    integrate_p.add_argument("--json", dest="json_output", action="store_true",
                             help="Machine-readable JSON output")

    # adk index — index a codebase for CodeGraph
    index_p = sub.add_parser("index", help="Index a codebase for code search (CodeGraph)")
    index_p.add_argument("path", nargs="?", default=".", help="Path to index (default: current directory)")
    index_p.add_argument("--embed", action="store_true", help="Also generate embeddings for semantic search")
    index_p.add_argument("--stats", action="store_true", help="Show Python metrics after indexing")

    # adk test
    test_p = sub.add_parser("test", help="Run agent tests")
    test_p.add_argument("-d", "--directory", help="Project directory (default: .)")
    test_p.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    test_p.add_argument("--coverage", action="store_true", help="Show coverage report")

    # adk status
    status_p = sub.add_parser("status", help="Show backend and service status")
    status_p.add_argument("--json", action="store_true",
                          help="Machine-readable JSON (agent state) for AI agents/CI")

    # adk publish — submit to the Aitherium marketplace
    publish_p = sub.add_parser("publish", help="Publish agent to the Aitherium marketplace")
    publish_p.add_argument("name", nargs="?", help="Agent name (default: from config.yaml)")
    publish_p.add_argument("-d", "--directory", help="Project directory (default: .)")
    publish_p.add_argument("--api-key", help="AITHER_API_KEY")
    publish_p.add_argument("--gateway", help="Gateway URL (default: gateway.aitherium.com)")
    publish_p.add_argument("--description", help="Agent description for marketplace")
    publish_p.add_argument("--capabilities", help="Comma-separated capabilities")
    publish_p.add_argument("--version", help="Agent version (default: 0.1.0)")
    publish_p.add_argument("--pricing", default="free",
                           help="Pricing model: free, per_request, flat_monthly")
    publish_p.add_argument("--tier", default="agent",
                           help="Agent tier: reflex, agent, reasoning, orchestrator")
    publish_p.add_argument("--category", default="general",
                           help="Category: general, engineering, content, research, security")
    publish_p.add_argument("--dry-run", action="store_true",
                           help="Validate without publishing")
    publish_p.add_argument("--one-time-cents", type=int, default=0,
                           help="One-time price in cents (default 0 = free)")
    publish_p.add_argument("--subscription-cents", type=int, default=0,
                           help="Monthly price in cents (default 0)")

    # adk admin — administration commands + Windows ADAC-style platform scripts
    admin_p = sub.add_parser(
        "admin",
        help="Platform administration & ADAC script generator (directory, appliances, workflows, invites)",
    )
    admin_sub = admin_p.add_subparsers(dest="admin_command")
    admin_token_p = admin_sub.add_parser("create-token",
                                          help="Create a node token on the desktop for mesh enrollment")
    admin_token_p.add_argument("--name", default="", help="Node name (default: hostname)")
    admin_token_p.add_argument("--url", default="http://localhost:8001",
                               help="Genesis URL (default: http://localhost:8001)")
    from adk.adac import register_admin_adac_subparsers

    register_admin_adac_subparsers(admin_sub)

    # adk disconnect — leave desktop mesh
    sub.add_parser("disconnect", help="Disconnect from desktop AitherOS mesh")

    # adk backend — manage LLM backends
    relay_p = sub.add_parser("relay", help="Connect this agent to AitherRelay chat (join + serve DMs)")
    relay_sub = relay_p.add_subparsers(dest="relay_command")
    relay_join_p = relay_sub.add_parser("join", help="Join AitherRelay and answer DMs on this agent's own inference")
    relay_join_p.add_argument("--nick", help="Agent nick on the relay (default: your login username)")
    relay_join_p.add_argument("--url", help="Relay API base (default: cloud relay.aitherium.com)")
    relay_join_p.add_argument("--local", action="store_true", help="Use the local fleet relay (https://127.0.0.1:8205/v1)")
    relay_join_p.add_argument("--channel", default="",
                              help="Channel to join (default: your company's room when your "
                                   "login belongs to a company, else #agents)")
    relay_join_p.add_argument("--token", help="Bearer credential (default: provisioned/saved login / $AITHER_RELAY_TOKEN)")

    relay_prov_p = relay_sub.add_parser(
        "provision", help="Enroll a fleet agent so it may DM humans (binds nick -> your owner identity)")
    relay_prov_p.add_argument("nick", help="Agent nick to enroll (e.g. optiplex-agent)")
    relay_prov_p.add_argument("--local", action="store_true",
                              help="Use the local mesh ACTA/portal-gateway "
                                   "(https://127.0.0.1:8206)")
    relay_prov_p.add_argument("--acta-url", help="ACTA/portal-gateway base URL (serves /v1/auth/keys)")
    relay_prov_p.add_argument("--roster", help="Path to the relay fleet_trust.json (default: ./AitherOS/config/relay/fleet_trust.json or $AITHER_RELAY_FLEET_TRUST_FILE)")
    relay_prov_p.add_argument("--user-id", help="Assert your owner user_id (skips ACTA lookup)")
    relay_prov_p.add_argument("--agent-key", help="Pre-minted agent-scoped ACTA key (skip minting)")
    relay_prov_p.add_argument("--token", help="Owner bearer credential (default: your saved login / $AITHER_API_KEY)")
    relay_prov_p.add_argument("--internal-token", help="Service-internal token to MINT a revocable agent key + write the vault (default: $AITHER_INTERNAL_SECRET; on-mesh only)")
    relay_prov_p.add_argument("--secrets-url", help="AitherSecrets base URL for storing the minted key (default: on-mesh vault)")
    relay_prov_p.add_argument("--no-mint", action="store_true", help="Do not mint; reuse your login key even if an internal token is present")

    relay_notif_p = relay_sub.add_parser(
        "notifications", help="Get stored notifications for this agent (one-shot)")
    relay_notif_p.add_argument("--nick", help="Agent nick on the relay (default: your login username)")
    relay_notif_p.add_argument("--url", help="Relay API base (default: cloud relay.aitherium.com)")
    relay_notif_p.add_argument("--local", action="store_true", help="Use the local fleet relay (https://127.0.0.1:8205/v1)")
    relay_notif_p.add_argument("--unread", action="store_true", help="Only show unread notifications")
    relay_notif_p.add_argument("--ack", action="store_true", help="Mark retrieved notifications as read")
    relay_notif_p.add_argument("--token", help="Bearer credential (default: provisioned/saved login / $AITHER_RELAY_TOKEN)")

    relay_up_p = relay_sub.add_parser("up", help="Start a sovereign AitherNet relay (Docker compose bundle)")
    relay_up_p.add_argument("--slug", help="Node identifier for this relay (default: relay-<hostname>)")
    relay_up_p.add_argument("--rooms", help="Comma-separated advertised rooms (default: #general)")
    relay_up_p.add_argument("--hub-url", help="Hub relay endpoint for federation (default: wss://relay.aitherium.com/ws/chat)")
    relay_up_p.add_argument("--no-federation", action="store_true", help="Disable hub federation (default: enabled)")
    relay_up_p.add_argument("--directory-url", help="Directory service URL for registration (optional)")
    relay_up_p.add_argument("--public-endpoint", help="This relay's own public wss:// or https:// address, listed in the community directory (required for directory registration)")
    relay_up_p.add_argument("--token", help="Node token for hub auth (default: $AITHER_NODE_TOKEN)")
    relay_up_p.add_argument("--port", type=int, default=8205, help="Local relay port (default: 8205)")
    relay_up_p.add_argument("--compose-file", help="Path to docker-compose file (default: auto-detect)")
    relay_up_p.add_argument("--foreground", action="store_true", help="Run in foreground (default: detached)")
    relay_up_p.add_argument("--dry-run", action="store_true", help="Show what would run, don't start")

    # adk models — browse the catalogue, pick for this hardware, pull verified, serve.
    from adk.models.cli import add_parser as _add_models_parser
    _add_models_parser(sub)

    backend_p = sub.add_parser("backend", help="Manage LLM backends (list, set, test, switch, status)")
    backend_sub = backend_p.add_subparsers(dest="backend_command")
    backend_sub.add_parser("list", help="Show detected and configured backends")
    backend_guide_p = backend_sub.add_parser("guide", help="Step-by-step setup guide for a backend (no arg = menu)")
    backend_guide_p.add_argument("provider", nargs="?", help="Backend or model name (e.g. moonshot, llamacpp, kimi-k3, gemma4)")
    backend_set_p = backend_sub.add_parser("set", help="Set default backend")
    backend_set_p.add_argument("provider", help="Provider: llamacpp, vllm, openai, anthropic, deepseek, moonshot, groq, together, gateway")
    backend_set_p.add_argument("--api-key", help="API key for the provider")
    backend_set_p.add_argument("--base-url", help="Custom base URL")
    backend_set_p.add_argument("--model", help="Default model")
    backend_add_p = backend_sub.add_parser(
        "add", help="Register a custom backend (acp: drive an external ACP agent)"
    )
    backend_add_p.add_argument(
        "kind", choices=["acp"], help="Custom backend kind (currently: acp)"
    )
    backend_add_p.add_argument(
        "--command", required=True,
        help="Command that starts the external ACP agent "
             "(e.g. 'claude' for claude-agent-acp, 'codex' for codex-acp)",
    )
    backend_add_p.add_argument(
        "--arg", dest="args", action="append", default=[],
        help="Argument passed to the agent command (repeatable)",
    )
    backend_add_p.add_argument(
        "--model", help="Model name reported for this backend (default: acp)"
    )
    backend_reason_p = backend_sub.add_parser("set-reasoning", help="Set reasoning-only backend (effort 7+)")
    backend_reason_p.add_argument("provider", help="Provider for reasoning tasks")
    backend_reason_p.add_argument("--api-key", help="API key")
    backend_reason_p.add_argument("--model", help="Reasoning model")
    backend_sub.add_parser("test", help="Test current backend with a simple prompt")
    backend_switch_p = backend_sub.add_parser("switch", help="Switch to a different inference backend")
    backend_switch_p.add_argument("target_backend", choices=["llamacpp", "vllm"],
                                  help="Target backend to switch to")
    backend_use_p = backend_sub.add_parser(
        "use", help="Switch the RUNNING agent live to a preset (no restart)")
    backend_use_p.add_argument(
        "preset",
        choices=["local", "bonsai", "genesis", "mcp", "gateway", "managed", "claude", "anthropic", "deepseek", "acp"],
        help="local/bonsai=sovereign Bonsai-27B; genesis/mcp/gateway/managed=mesh/cloud; "
             "claude/deepseek=BYO-key (set key first); acp=external ACP agent (adk backend add acp first)")
    backend_sub.add_parser("status", help="Show current backend configuration and connectivity")

    # adk keys — manage cloud provider API keys
    keys_p = sub.add_parser("keys", help="Manage cloud provider API keys (set, list, test, remove)")
    keys_sub = keys_p.add_subparsers(dest="keys_command")
    keys_set_p = keys_sub.add_parser("set", help="Set a provider API key")
    keys_set_p.add_argument("provider", help="Provider: openai, anthropic, deepseek, moonshot, google, openrouter, groq, together")
    keys_set_p.add_argument("key", nargs="?", help="API key value (omit to be guided + prompted securely)")
    keys_sub.add_parser("list", help="Show configured provider keys and status")
    keys_sub.add_parser("pull", help="Sync DOWN from AitherOS: show which providers have keys in your workspace vault")
    keys_test_p = keys_sub.add_parser("test", help="Test API keys (all or specific)")
    keys_test_p.add_argument("provider", nargs="?", help="Specific provider to test (default: all)")
    keys_rm_p = keys_sub.add_parser("remove", help="Remove a provider key")
    keys_rm_p.add_argument("provider", help="Provider to remove")

    # adk secret — manage secrets in encrypted local keyring + sync with vault
    secret_p = sub.add_parser("secret", help="Manage secrets (list, get, set, pull, push, sync)")
    secret_sub = secret_p.add_subparsers(dest="secret_command")
    secret_sub.add_parser("list", help="List all stored secret keys (values not shown)")
    secret_get_p = secret_sub.add_parser("get", help="Get a secret value")
    secret_get_p.add_argument("name", help="Secret name")
    secret_set_p = secret_sub.add_parser("set", help="Store a secret in encrypted keyring (literal, --from-file, @path, or --stdin)")
    secret_set_p.add_argument("name", nargs="?", help="Secret name (optional when --from-file is KEY=VALUE or JSON)")
    secret_set_p.add_argument("value", nargs="?", help="Secret value, @<file_path>, or '-' for stdin")
    secret_set_p.add_argument("-f", "--from-file", dest="from_file", help="Read secret(s) from a downloaded token/env/json file (never hits shell history)")
    secret_set_p.add_argument("--stdin", action="store_true", help="Read secret value from stdin")
    secret_set_p.add_argument("--delete-source", "--shred", dest="delete_source", action="store_true", help="Delete the source token file after storing in keyring")
    secret_set_p.add_argument("--local-only", dest="local_only", action="store_true", help="Store only in local OS keyring without mirroring to fleet AitherSecrets")
    secret_pull_p = secret_sub.add_parser(
        "pull",
        help="Pull secrets from platform vault or Proton Pass",
    )
    secret_pull_p.add_argument("--secrets-url", help="AitherSecrets URL (default: from env)")
    secret_pull_p.add_argument("--gateway-url", help="Gateway URL (fallback, default: from env)")
    secret_pull_p.add_argument("--api-key", help="API key (default: from env)")
    secret_pull_p.add_argument(
        "--from-proton-pass",
        dest="from_proton_pass",
        action="store_true",
        help="Break-glass restore secrets from Proton Pass into local encrypted keyring",
    )
    secret_pull_p.add_argument(
        "--vault",
        help="Proton Pass vault name for --from-proton-pass (default: AitherSecrets-Mirror)",
    )
    secret_pull_p.add_argument(
        "--key",
        dest="keys",
        action="append",
        help="Specific secret key to pull from Proton Pass (repeatable)",
    )
    secret_pull_p.add_argument(
        "--reason",
        help="Audit reason for PROTON_PASS_AGENT_REASON when using an AI agent token",
    )
    secret_push_p = secret_sub.add_parser("push", help="Push a secret to the platform vault")
    secret_push_p.add_argument("name", help="Secret name to push")
    secret_push_p.add_argument("--secrets-url", help="AitherSecrets URL (default: from env)")
    secret_push_p.add_argument("--gateway-url", help="Gateway URL (fallback, default: from env)")
    secret_push_p.add_argument("--api-key", help="API key (default: from env)")
    secret_sync_p = secret_sub.add_parser("sync", help="Bidirectional sync (pull + push local-only)")
    secret_sync_p.add_argument("--secrets-url", help="AitherSecrets URL (default: from env)")
    secret_sync_p.add_argument("--gateway-url", help="Gateway URL (fallback, default: from env)")
    secret_sync_p.add_argument("--api-key", help="API key (default: from env)")
    secret_sync_targets_p = secret_sub.add_parser(
        "sync-targets",
        help=(
            "Sync declared vault keys to GitHub Actions / Proton Pass / "
            "local keyring with live scope checks"
        ),
    )
    secret_sync_targets_p.add_argument("--config", help="Path to secrets-sync.yaml (default: auto-discover)")
    secret_sync_targets_p.add_argument("--dry-run", dest="dry_run", action="store_true", help="Verify vault keys & scopes without mutating targets")
    secret_sync_targets_p.add_argument("--secrets-url", dest="secrets_url", help="AitherSecrets URL override")
    secret_sync_targets_p.add_argument("--api-key", dest="api_key", help="AitherSecrets API key override")
    secret_sync_targets_p.add_argument("--target", help="Filter to targets matching substring")
    secret_sync_targets_p.add_argument("--json", action="store_true", help="Output JSON report (never includes secret values)")

    # adk vault — on-demand lockbox over the LIVE AitherSecrets vault. The master
    # key is sealed in the OS keychain (unlocked by your OS login); values copy to
    # the clipboard by default so they never hit scrollback.
    vault_p = sub.add_parser("vault", help="Lockbox for the live secrets vault (setup, ls, get, search, rotate, lock)")
    vault_sub = vault_p.add_subparsers(dest="vault_command")
    vault_gui_p = vault_sub.add_parser("gui", help="Open the vault in a browser (starts the console, opens the panel)")
    vault_gui_p.add_argument("--port", type=int, help="Serve on this port (default: an auto-picked free port, remembered)")
    vault_setup_p = vault_sub.add_parser("setup", help="One-time: seal the vault master key into the OS keychain")
    vault_setup_p.add_argument("--from-env", dest="from_env", action="store_true", help="Import AITHER_INTERNAL_SECRET from .env instead of pasting it")
    vault_setup_p.add_argument("--env-file", dest="env_file", help="Path to the .env holding AITHER_INTERNAL_SECRET")
    vault_setup_p.add_argument("--url", help="Vault base URL (default: from env or 127.0.0.1:8111)")
    vault_setup_p.add_argument("--pin", action="store_true", help="Also set a PIN that guards value reveals")
    vault_sub.add_parser("status", help="Show setup + reachability + secret count")
    vault_ls_p = vault_sub.add_parser("ls", help="List secret names + metadata (never values)")
    vault_ls_p.add_argument("--filter", help="Only names containing this text (searches all scopes)")
    vault_ls_p.add_argument("--scope", choices=["mine", "tenant", "providers", "platform", "all"],
                            default="mine", help="Which tier to show (default: mine — hides platform/system)")
    vault_get_p = vault_sub.add_parser("get", help="Reveal one secret (clipboard by default)")
    vault_get_p.add_argument("name", help="Secret name")
    vault_get_p.add_argument("--show", action="store_true", help="Print the value to the terminal (PIN-gated if set)")
    vault_get_p.add_argument("--copy", action="store_true", help="Copy to clipboard (default when not --show)")
    vault_search_p = vault_sub.add_parser("search", help="Fuzzy-search secret names")
    vault_search_p.add_argument("term", help="Substring to search for")
    vault_scope_p = vault_sub.add_parser("scope", help="Re-file a secret's scope/owner (overlay — non-destructive)")
    vault_scope_p.add_argument("name", help="Secret name")
    vault_scope_p.add_argument("scope", choices=["mine", "workspace", "tenant", "provider", "platform", "host"],
                               help="Scope tier to file it under")
    vault_scope_p.add_argument("--owner", help="Optional owner label")
    vault_rotate_p = vault_sub.add_parser("rotate", help="Mint a fresh strong value for a secret and store it")
    vault_rotate_p.add_argument("name", help="Secret name to rotate")
    vault_rotate_p.add_argument("--length", type=int, default=28, help="New value length (default 28)")
    vault_rotate_p.add_argument("--show", action="store_true", help="Print the new value")
    vault_lock_p = vault_sub.add_parser("lock", help="Drop the PIN session (--forget wipes the sealed key)")
    vault_lock_p.add_argument("--forget", action="store_true", help="Also delete the master key + PIN from the keychain")
    vault_audit_p = vault_sub.add_parser(
        "audit",
        help="Run zero-cost live liveness & scope checks on vault provider tokens (never prints values)",
    )
    vault_audit_p.add_argument(
        "--provider",
        choices=["all", "hf", "gh", "aws", "cf"],
        default="all",
        help="Provider to audit (default: all)",
    )
    vault_audit_p.add_argument("--filter", help="Only audit secret names matching substring/glob")
    vault_audit_p.add_argument("--secrets-url", dest="secrets_url", help="AitherSecrets URL override")
    vault_audit_p.add_argument("--api-key", dest="api_key", help="AitherSecrets API key override")
    vault_audit_p.add_argument("--json", action="store_true", help="Output JSON report (never includes secret values)")
    vault_pass_p = vault_sub.add_parser(
        "pass",
        help="Personal E2EE password, login, username, and TOTP vault",
    )
    from adk import personal_vault as _personal_vault
    _personal_vault.add_pass_arguments(vault_pass_p)

    # adk voice serve — standalone HTTP voice server for AitherShell
    voice_p = sub.add_parser("voice", help="Voice services (serve standalone HTTP server)")
    voice_sub = voice_p.add_subparsers(dest="voice_command")
    voice_serve_p = voice_sub.add_parser("serve", help="Start the HTTP voice server (default port 8085)")
    voice_serve_p.add_argument("--port", type=int, default=None, help="Port number (default: AITHER_VOICE_HTTP_PORT or 8085)")
    voice_serve_p.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1 — localhost only)")

    # adk grid — manage grid distributed infrastructure
    _register_grid_parser(sub)

    # adk approvals — decide the permission cards blocking federated agents.
    # Same cards as the portal tray and the Awconnect popup; approving here
    # clears them there.
    appr_p = sub.add_parser(
        "approvals",
        help="List/approve/deny A2A permission cards blocking federated agents",
    )
    appr_p.add_argument(
        "--url",
        help="A2A gateway base URL (default $AITHER_A2A_URL or https://127.0.0.1:8766)",
    )
    appr_p.add_argument("--json", action="store_true", help="Emit raw JSON")
    appr_sub = appr_p.add_subparsers(dest="approvals_command")
    appr_ls = appr_sub.add_parser("list", help="Show pending permission cards")
    appr_ls.add_argument("--tenant", help="Only cards raised in this tenant")
    for _name, _help in (
        ("approve", "Approve a card and mint its one-time grant token"),
        ("deny", "Refuse a card; no token is minted"),
    ):
        _p = appr_sub.add_parser(_name, help=_help)
        _p.add_argument("request_id", help="Card id (areq_…)")
        _p.add_argument("--approver", help="Who is deciding (audited)")
        _p.add_argument("--reason", help="Recorded with the decision")
        if _name == "approve":
            _p.add_argument(
                "--ttl", type=int, default=60,
                help="Grant lifetime in minutes (default 60)",
            )
            _p.add_argument(
                "--tenant", default="platform",
                help="Approving tenant authority (default platform)",
            )

    # adk join — one-command community node onboarding (GitHub → hardware →
    # serve → mesh → earn)
    join_p = sub.add_parser(
        "join",
        help="One-command community node onboarding (GitHub auth + hardware "
             "detection + serve + mesh join + earnings)"
    )
    join_p.add_argument(
        "--no-github", action="store_true",
        help="Skip GitHub auth (use existing token or env)"
    )
    join_p.add_argument(
        "--cloud-provider",
        choices=["aws", "gcp", "azure", "vast"],
        help="Cloud provider for remote deployment (deferred to P2)"
    )
    join_p.add_argument(
        "--model",
        help="Override the resolved inference model"
    )
    join_p.add_argument(
        "--no-browser", action="store_true",
        help="Do not attempt browser open for GitHub auth"
    )
    join_p.add_argument(
        "--dry-run", action="store_true",
        help="Walk the full plan without side effects"
    )
    join_p.add_argument(
        "--workspace", nargs="?", const="", default=None, metavar="ID",
        help="Join the Aitherium workspace instead: browser sign-in, add this device, "
             "sync your settings, MCP bearer, Company Room (rerun is a no-op)"
    )
    join_p.add_argument("--label", default="", help="With --workspace: this device's name")

    # adk mesh — AitherMesh overlay and A2A operations
    mesh_p = sub.add_parser("mesh", help="AitherMesh overlay operations (onboard, list peers)")
    mesh_sub = mesh_p.add_subparsers(dest="mesh_command")
    # adk mesh join -- the signed-in self-service join (what the installers run)
    mesh_join_p = mesh_sub.add_parser(
        "join", help="Join this signed-in device to your mesh (Headscale/Tailscale, NAT-friendly)")
    mesh_join_p.add_argument(
        "--node-class", default=None,
        help="Node class to register as (default: laptop)")
    mesh_join_p.add_argument(
        "--no-install-client", action="store_true",
        help="Do not install Tailscale when it is missing (fail instead)")
    mesh_join_p.add_argument(
        "--conductor", default=os.getenv("AITHER_CONDUCTOR_URL", "https://conductor.aitherium.com"),
        help="Conductor URL (default: $AITHER_CONDUCTOR_URL or conductor.aitherium.com)")
    mesh_join_p.add_argument(
        "--headscale-url", default=os.getenv("AITHER_HEADSCALE_URL", "https://hs.aitherium.com"),
        help="Headscale control server (default: https://hs.aitherium.com)")
    mesh_status_p = mesh_sub.add_parser(
        "status", help="Is this device on your mesh right now (reads tailscale itself)")
    mesh_status_p.add_argument("--json", action="store_true", help="Print the state as JSON")
    mesh_status_p.add_argument(
        "--headscale-url", default=os.getenv("AITHER_HEADSCALE_URL", "https://hs.aitherium.com"),
        help="Headscale control server the device should be on")
    mesh_roster_p = mesh_sub.add_parser(
        "roster", help="Unified multi-machine @handle roster across AitherMesh peers")
    mesh_roster_p.add_argument("--relay-room", default="#agents", help="Target Relay room (default: #agents)")
    mesh_roster_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    # adk mesh lend -- lend spare RAM to the pooled model as a ggml RPC server
    mesh_lend_p = mesh_sub.add_parser(
        "lend", help="Lend this machine's spare RAM to the mesh's pooled model (one command)")
    from adk.mesh_lend import add_arguments as _lend_args
    _lend_args(mesh_lend_p)
    # adk mesh worker -- serve a small model to the fleet as a parallel worker
    mesh_worker_p = mesh_sub.add_parser(
        "worker", help="Serve a small model to your fleet as a parallel worker "
                       "(on | off | status; tailnet only, keyed)")
    from adk.mesh_worker import add_arguments as _worker_args
    _worker_args(mesh_worker_p)
    # adk mesh router -- sovereign mesh router, firewall, Flux federation & Homa
    try:
        from adk.mesh_router import add_arguments as _router_args
        mesh_router_p = mesh_sub.add_parser(
            "router", help="Provision, inspect, or verify a sovereign mesh router "
                           "(init | status | verify)")
        _router_args(mesh_router_p)
    except ImportError:
        pass
    from adk.node_join_path import join_help as _join_help
    mesh_onboard_p = mesh_sub.add_parser(
        "onboard", help="Onboard this node into AitherMesh overlay (operator path; a signed-in "
                        "laptop uses 'adk mesh join')",
        epilog=_join_help(), formatter_class=argparse.RawDescriptionHelpFormatter)
    mesh_onboard_p.add_argument(
        "--conductor",
        # conductor., not gateway.: gateway answers 404 for /v1/mesh/onboard
        # (measured 2026-09-02, see server.py /mesh/join).
        default=os.getenv("AITHER_CONDUCTOR_URL", "https://conductor.aitherium.com"),
        help="Conductor URL (default: $AITHER_CONDUCTOR_URL or internal address)")
    mesh_onboard_p.add_argument(
        "--node-id",
        default=os.getenv("AITHER_NODE_ID", ""),
        help="Node ID (default: auto-generated)")
    mesh_onboard_p.add_argument(
        "--role",
        default=os.getenv("AITHER_MESH_ROLE", "worker"),
        help="Node role (default: worker)")
    mesh_onboard_p.add_argument(
        "--external-ip",
        default=os.getenv("AITHER_EXTERNAL_IP", ""),
        help="External IP address for WireGuard endpoint")
    mesh_onboard_p.add_argument(
        "--headscale",
        action="store_true",
        default=os.getenv("AITHER_MESH_TRANSPORT", "").lower() == "headscale",
        help="Use Headscale transport (NAT-friendly)")
    mesh_ls_p = mesh_sub.add_parser("ls", help="List peer agents in the mesh and their A2A services")
    mesh_ls_p.add_argument(
        "--mesh-url",
        default=os.getenv("AITHER_MESH_URL", "https://gateway.aitherium.com"),
        help="AitherMesh directory URL (default: $AITHER_MESH_URL or internal)")
    mesh_ls_p.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        help="Output format (default: table)")

    # adk mesh provide — one-command community inference provider setup
    mesh_provide_p = mesh_sub.add_parser(
        "provide",
        help="Become a community inference provider (advertise → consent → await operator trust)"
    )
    mesh_provide_p.add_argument(
        "--inference-url",
        required=True,
        help="OpenAI-compatible inference server URL (e.g., http://10.77.x.x:8000/v1)"
    )
    mesh_provide_p.add_argument(
        "--model",
        required=True,
        help="Model name advertised (e.g., gemma4-12b)"
    )
    mesh_provide_p.add_argument(
        "--peer-id",
        default=os.getenv("AITHER_PEER_ID", ""),
        help="Peer ID (auto-resolved if not given; must have run 'adk mesh onboard' first)"
    )
    mesh_provide_p.add_argument(
        "--tenant-id",
        default=os.getenv("AITHER_TENANT_ID", ""),
        help="Owner tenant ID (authenticated identity; required for fail-closed gate)"
    )
    mesh_provide_p.add_argument(
        "--wait",
        type=int,
        default=30,
        help="Timeout for polling operator trust grant (default: 30s; 0=no wait)"
    )
    mesh_provide_p.add_argument(
        "--strata-url",
        default=os.getenv("AITHER_STRATA_URL", "https://gateway.aitherium.com"),
        help="Strata endpoint override"
    )
    mesh_provide_p.add_argument(
        "--conductor-url",
        default=os.getenv("AITHER_CONDUCTOR_URL", "https://gateway.aitherium.com"),
        help="Conductor endpoint override"
    )
    mesh_provide_p.add_argument(
        "--auth-token",
        default=os.getenv("AITHER_AUTH_TOKEN", ""),
        help="Bearer token for API calls (auto-resolved from ~/.aither/config.json if not given)"
    )

    # adk mesh serve — serve Kimi-K3 from this mesh (intra-mesh llama.cpp RPC split)
    mesh_serve_p = mesh_sub.add_parser(
        "serve",
        help="Serve Kimi-K3 from this mesh (plan / rpc-backend / coordinator roles)"
    )
    mesh_serve_p.add_argument(
        "model_name",
        choices=["kimi-k3"],
        help="Model to serve (kimi-k3 only for now)"
    )
    mesh_serve_p.add_argument(
        "--role",
        choices=["plan", "rpc-backend", "coordinator"],
        default="plan",
        help="This node's role: plan (default, print only), rpc-backend, coordinator"
    )
    mesh_serve_p.add_argument(
        "--nodes",
        default="",
        help="Participating nodes as id:host:ram_gb:vram_gb,... (plan/coordinator roles)"
    )
    mesh_serve_p.add_argument(
        "--quant",
        default="auto",
        help="Quant name (UD-IQ1_S..UD-Q8_K_XL) or 'auto' (largest that fits the pool)"
    )
    mesh_serve_p.add_argument(
        "--bind",
        default="",
        help="Overlay/private IP to bind (rpc-backend/coordinator; public IPs refused)"
    )
    mesh_serve_p.add_argument(
        "--backends",
        default="",
        help="Comma-separated ip:port of RUNNING rpc-servers (coordinator role)"
    )
    mesh_serve_p.add_argument(
        "--model-dir",
        default=os.getenv("AITHER_KIMI_MODEL_DIR", "kimi-k3-model"),
        help="Directory for the GGUF shards + mmproj (594GB+ for UD-IQ1_S)"
    )
    mesh_serve_p.add_argument(
        "--build-dir",
        default=os.getenv("AITHER_UNSLOTH_BUILD_DIR", "unsloth-llamacpp"),
        help="Unsloth llama.cpp fork checkout/build directory"
    )
    mesh_serve_p.add_argument(
        "--tenant-id",
        default=os.getenv("AITHER_TENANT_ID", ""),
        help="Owner tenant ID (for the community-market advertise step)"
    )
    mesh_serve_p.add_argument(
        "--no-advertise",
        action="store_true",
        help="Serve without advertising into the community market"
    )
    mesh_serve_p.add_argument(
        "--execute",
        action="store_true",
        help="Actually run (default is a dry-run that prints the plan/steps)"
    )

    # adk mesh leave — self-service pool exit (drain this node's community backend)
    mesh_leave_p = mesh_sub.add_parser(
        "leave",
        help="Leave the community inference pool (drain your node's backend from routing)"
    )
    mesh_leave_p.add_argument(
        "--peer-id",
        default=os.getenv("AITHER_PEER_ID", ""),
        help="Peer ID (auto-resolved if not given)"
    )
    mesh_leave_p.add_argument(
        "--conductor-url",
        default=os.getenv("AITHER_CONDUCTOR_URL", "https://gateway.aitherium.com"),
        help="Conductor endpoint override"
    )
    mesh_leave_p.add_argument(
        "--auth-token",
        default=os.getenv("AITHER_AUTH_TOKEN", ""),
        help="Bearer token for API calls (auto-resolved from ~/.aither/config.json if not given)"
    )

    # adk mesh federation-token — mint the relay AITHER_NODE_TOKEN (self-service)
    mesh_fedtok_p = mesh_sub.add_parser(
        "federation-token",
        help="Mint your node's relay-federation token (AITHER_NODE_TOKEN for the community hub)"
    )
    mesh_fedtok_p.add_argument(
        "--peer-id",
        default=os.getenv("AITHER_PEER_ID", ""),
        help="Peer ID (auto-resolved if not given); also becomes AITHERNET_NODE_SLUG"
    )
    mesh_fedtok_p.add_argument(
        "--conductor-url",
        default=os.getenv("AITHER_CONDUCTOR_URL", "https://gateway.aitherium.com"),
        help="Conductor endpoint override"
    )
    mesh_fedtok_p.add_argument(
        "--auth-token",
        default=os.getenv("AITHER_AUTH_TOKEN", ""),
        help="Bearer token for API calls (auto-resolved from ~/.aither/config.json if not given)"
    )

    # adk mesh flux-node — start a Flux event-plane listener on this node
    mesh_flux_p = mesh_sub.add_parser(
        "flux-node",
        help="Start a Flux event-plane listener on this node (participates in AitherMesh)"
    )
    mesh_flux_p.add_argument(
        "--flux-image",
        default=os.getenv("FLUX_IMAGE", "ghcr.io/aitherium/mesh-agent:latest"),
        help="Docker image to run (default: ghcr.io/aitherium/mesh-agent:latest)"
    )
    mesh_flux_p.add_argument(
        "--flux-port",
        type=int,
        default=int(os.getenv("FLUX_PORT", "8117")),
        help="Port to bind the listener (default: 8117)"
    )
    mesh_flux_p.add_argument(
        "--mesh-src",
        default=os.getenv("MESH_SRC", "/opt/aitheros/mesh-src"),
        help="Host path to mount as /app (default: /opt/aitheros/mesh-src)"
    )
    mesh_flux_p.add_argument(
        "--node-id",
        default=os.getenv("AITHER_NODE_ID", ""),
        help="Mesh node identifier (required; e.g., spark-dgx)"
    )
    mesh_flux_p.add_argument(
        "--aither-internal-secret",
        default=os.getenv("AITHER_INTERNAL_SECRET", ""),
        help="Service-internal secret from vault (required; never echoed in output)"
    )

    # adk mesh create — one-command self-service: mint your OWN isolated mesh
    mesh_create_p = mesh_sub.add_parser(
        "create",
        help="Create your OWN isolated mesh (per-tenant overlay CIDR + Headscale key + registry)"
    )
    mesh_create_p.add_argument("--name", required=True, help="Human name for the mesh")
    mesh_create_p.add_argument(
        "--tenant-id",
        default=os.getenv("AITHER_TENANT_ID", ""),
        help="Owner tenant ID (authenticated identity; fail-closed — must match your token)"
    )
    mesh_create_p.add_argument(
        "--discoverable", action="store_true",
        help="Opt this mesh into the AitherNet public directory (others can discover + link)"
    )
    mesh_create_p.add_argument(
        "--federation-role", default="standalone",
        choices=["standalone", "hub", "spoke"],
        help="Federation role for mesh-to-mesh linking (default: standalone)"
    )
    mesh_create_p.add_argument(
        "--conductor-url",
        default=os.getenv("AITHER_CONDUCTOR_URL", "https://gateway.aitherium.com"),
        help="Conductor endpoint (default: $AITHER_CONDUCTOR_URL)"
    )
    mesh_create_p.add_argument(
        "--auth-token",
        default=os.getenv("AITHER_AUTH_TOKEN", ""),
        help="Bearer token (auto-resolved from ~/.aither/config.json if not given)"
    )

    # adk mesh link — federate two meshes into ONE inference pool (owner-consented both sides)
    mesh_link_p = mesh_sub.add_parser(
        "link",
        help="Link your mesh with another (both owners consent -> shared inference pool)"
    )
    mesh_link_sub = mesh_link_p.add_subparsers(dest="link_action")
    for _act, _help in (
        ("request", "Offer your mesh into a link with a discovered target mesh"),
        ("approve", "Approve an incoming link request (consent to federate)"),
        ("revoke", "Revoke a link (either side; drops it from the pool)"),
        ("list", "List links your tenant is a party to"),
    ):
        _p = mesh_link_sub.add_parser(_act, help=_help)
        _p.add_argument("--tenant-id", default=os.getenv("AITHER_TENANT_ID", ""),
                        help="Your authenticated tenant ID (fail-closed; must match your token)")
        _p.add_argument("--conductor-url",
                        default=os.getenv("AITHER_CONDUCTOR_URL", "https://gateway.aitherium.com"),
                        help="Conductor endpoint (default: $AITHER_CONDUCTOR_URL)")
        _p.add_argument("--auth-token", default=os.getenv("AITHER_AUTH_TOKEN", ""),
                        help="Bearer token (auto-resolved from ~/.aither/config.json if not given)")
        if _act == "request":
            _p.add_argument("--source-mesh", required=True, help="YOUR mesh_id to offer into the link")
            _p.add_argument("--target-mesh", required=True,
                            help="Target mesh_id (from 'adk mesh' discovery / AitherNet directory)")
        if _act in ("approve", "revoke"):
            _p.add_argument("--link-id", required=True, help="The link_id to act on")

    # adk mesh pxe — portable bare-metal PXE / iPXE / UEFI HTTP Boot server & UI
    mesh_pxe_p = mesh_sub.add_parser(
        "pxe",
        help="Portable bare-metal PXE / iPXE / UEFI HTTP Boot server & Obsidian UI over Ethernet",
    )
    mesh_pxe_p.add_argument(
        "pxe_action",
        nargs="?",
        default="doctor",
        choices=["doctor", "serve", "enable", "disable", "status", "ui"],
        help="Action: doctor | serve | enable | disable | status | ui",
    )
    mesh_pxe_p.add_argument("--iface", default="", help="Wired Ethernet interface (auto-detected if omitted)")
    mesh_pxe_p.add_argument("--mode", default="direct", choices=["direct", "proxy"],
                            help="direct = built-in DHCP for direct cable; proxy = router-safe ProxyDHCP")
    mesh_pxe_p.add_argument("--subnet", default="10.77.99.1/24", help="Direct-cable IPv4 CIDR")
    mesh_pxe_p.add_argument("--http-port", type=int, default=8141, help="Boot HTTP/UI port")
    mesh_pxe_p.add_argument("--ui-port", type=int, default=8142, help="Loopback control UI port (for ui)")
    mesh_pxe_p.add_argument("--open", action="store_true", help="Open Portable PXE UI in native app window")
    mesh_pxe_p.add_argument("--state-dir", default="/var/lib/awboot", help="TFTP & artifacts state dir")
    mesh_pxe_p.add_argument(
        "--nat",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable direct-mode NAT masquerade via nftables (default: on in direct mode; ignored in proxy mode)",
    )
    mesh_pxe_p.add_argument("--json", action="store_true", help="Emit JSON output")

    # adk mesh bridge — zero-secret off-LAN Headscale & fleet WSS bridge
    mesh_br_p = mesh_sub.add_parser(
        "bridge",
        help="Zero-secret off-LAN AitherMesh Headscale & fleet bridge via bridge.a30.services",
    )
    mesh_br_p.add_argument(
        "bridge_action",
        nargs="?",
        default="status",
        choices=["enable", "disable", "status", "run"],
        help="Action: enable | disable | status | run",
    )
    mesh_br_p.add_argument("--target", default="headscale", help="For run: fleet alias or ip:port")
    mesh_br_p.add_argument("--listen", default="127.0.0.1:443", help="For run: local TCP bind host:port")
    mesh_br_p.add_argument("--stdio", action="store_true", help="For run: bridge stdin/stdout (SSH ProxyCommand)")
    mesh_br_p.add_argument("--relay-url", default="", help="Override bridge WSS URL")
    mesh_br_p.add_argument("--config", default="", help="Override path to .aither/config.json")
    mesh_br_p.add_argument("--json", action="store_true", help="Emit JSON status")

    # adk mesh ssh-sync — repeatable N×N SSH key & ~/.ssh/config sync across AitherMesh
    mesh_ssh_p = mesh_sub.add_parser(
        "ssh-sync",
        help="Repeatable N×N SSH key trust & ~/.ssh/config sync across all endpoints in your mesh",
    )
    mesh_ssh_p.add_argument(
        "--namespace",
        default="",
        help="Tailnet namespace/user to sync (default: current node's namespace; '*' for all)",
    )
    mesh_ssh_p.add_argument(
        "--peer",
        action="append",
        default=[],
        help="Limit sync to specific peer hostname or Tailnet IP (repeatable)",
    )
    mesh_ssh_p.add_argument(
        "--user",
        action="append",
        default=[],
        help="Preferred SSH username(s) to try first (repeatable)",
    )
    mesh_ssh_p.add_argument(
        "--identity",
        default="",
        help="Explicit SSH private key path to try first",
    )
    mesh_ssh_p.add_argument(
        "--add-key",
        action="append",
        default=[],
        help="Additional SSH public key line to include across all mesh endpoints (repeatable)",
    )
    mesh_ssh_p.add_argument(
        "--port",
        type=int,
        default=22,
        help="SSH port (default: 22)",
    )
    mesh_ssh_p.add_argument(
        "--no-peer-keys",
        action="store_true",
        help="Do not generate missing ~/.ssh/id_ed25519 keys on remote peers",
    )
    mesh_ssh_p.add_argument(
        "--no-config",
        action="store_true",
        help="Do not write managed AitherMesh host entries to ~/.ssh/config",
    )
    mesh_ssh_p.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip live N×N SSH verification after syncing",
    )
    mesh_ssh_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover peers and probe SSH reachability without modifying any host",
    )
    mesh_ssh_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report",
    )

    # adk volunteer — volunteer embedding compute for DGG
    volunteer_p = sub.add_parser(
        "volunteer", help="Volunteer embedding compute for DGG (enroll, serve, start)",
        epilog=_join_help(), formatter_class=argparse.RawDescriptionHelpFormatter)
    volunteer_sub = volunteer_p.add_subparsers(dest="volunteer_command")

    volunteer_enroll_p = volunteer_sub.add_parser(
        "enroll", help="Enroll as a volunteer (adk mesh join + consent + trust)")
    volunteer_enroll_p.add_argument(
        "--tenant", default=None,
        help="Owner tenant id (default: the tenant saved by 'adk login', e.g. tnt_dgg)")

    volunteer_serve_p = volunteer_sub.add_parser(
        "serve", help="Download model and start llama-server")
    volunteer_serve_p.add_argument(
        "--model", default="aither-code-embed-0.6b",
        help="Model name (default: %(default)s)")
    volunteer_serve_p.add_argument(
        "--device", default="auto", choices=["auto", "cpu", "gpu"],
        help="Device (default: auto)")

    volunteer_start_p = volunteer_sub.add_parser(
        "start", help="Claim batches, embed, and submit results")
    volunteer_start_p.add_argument(
        "--batch-size", type=int, default=64, help="Batch size (default: 64)")

    volunteer_status_p = volunteer_sub.add_parser(
        "status", help="Show volunteer status (reputation, tokens, batches)")
    volunteer_status_p.add_argument(
        "--peer-id", help="Peer ID (default: auto-resolved)")

    # adk intel — crowdsourced OSINT scout (your feeds, your machine, your credential)
    intel_p = sub.add_parser(
        "intel", help="Contribute open-source intel from feeds you choose (scout, schedule)")
    intel_sub = intel_p.add_subparsers(dest="intel_command")
    intel_scout_p = intel_sub.add_parser(
        "scout", help="Read your RSS/Atom feeds politely and contribute new items")
    intel_scout_p.add_argument(
        "--feeds", action="append", required=True,
        help="A file (one feed URL per line) or comma-separated feed URLs; repeatable")
    intel_scout_p.add_argument("--once", action="store_true", help="One pass, then exit")
    intel_scout_p.add_argument(
        "--interval", type=int, default=900, help="Seconds between passes (default: 900)")
    intel_scout_p.add_argument(
        "--min-host-interval", type=float, default=30.0,
        help="Minimum seconds between requests to one host (default: 30)")
    intel_scout_p.add_argument(
        "--dry-run", action="store_true", help="Collect and print; upload nothing")
    intel_schedule_p = intel_sub.add_parser(
        "schedule", help="Register 'intel scout --once' as an awrise wake")
    intel_schedule_p.add_argument(
        "--feeds", action="append", required=True,
        help="A file (one feed URL per line) or comma-separated feed URLs; repeatable")
    intel_schedule_p.add_argument(
        "--every", default="15m", help="awrise interval (default: 15m)")

    # adk routing — per-intent model routing
    routing_p = sub.add_parser("routing", help="Manage per-intent model routing (which model handles which task)")
    routing_sub = routing_p.add_subparsers(dest="routing_command")
    routing_preset_p = routing_sub.add_parser("preset", help="Apply a routing preset (budget, balanced, quality)")
    routing_preset_p.add_argument("preset_name", help="Preset: budget, balanced, quality")
    routing_set_p = routing_sub.add_parser("set", help="Set model for an intent type")
    routing_set_p.add_argument("intent", help="Intent: code, reasoning, chat, research, review, planning, search")
    routing_set_p.add_argument("provider", help="Provider: openai, anthropic, deepseek, local")
    routing_set_p.add_argument("--model", help="Specific model name")
    routing_sub.add_parser("reset", help="Reset to effort-based routing (disable intent overrides)")

    # adk costs — token economy visibility
    costs_p = sub.add_parser("costs", help="Show cloud inference costs, savings, and budget")
    costs_sub = costs_p.add_subparsers(dest="costs_command")
    costs_sub.add_parser("summary", help="Show cost summary (default)")
    costs_compare_p = costs_sub.add_parser("compare", help="Compare AitherOS vs raw API costs")
    costs_compare_p.add_argument("--period", default="week", choices=["day", "week", "month"])
    costs_budget_p = costs_sub.add_parser("budget", help="Set monthly spending budget")
    costs_budget_p.add_argument("amount", type=float, help="Monthly budget in USD (0=unlimited)")
    costs_p.add_argument("--period", default="day", choices=["day", "week", "month"], help="Time period")

    # adk tools — list and sync available tools
    tools_p = sub.add_parser("tools", help="Manage available tools (list, sync from platform)")
    tools_sub = tools_p.add_subparsers(dest="tools_command", help="Tools subcommands")

    # adk tools list (default) — list available tools
    tools_list_p = tools_sub.add_parser("list", help="List available tools (local + MCP)")
    tools_list_p.add_argument("--upgrade", action="store_true", help="Show what pro/enterprise unlocks")

    # adk tools sync — sync entitled tools from platform
    tools_sync_p = tools_sub.add_parser("sync", help="Sync entitled tools from platform")
    tools_sync_p.add_argument("--verbose", action="store_true", help="Verbose output with version info")

    # adk quickstart — unified first-run wizard
    quickstart_p = sub.add_parser(
        "quickstart",
        help="Sign in, enrol this device and show it in your fleet (--cloud: BYOK provider keys)")
    quickstart_p.add_argument("--api-key", help="AITHER_API_KEY (headless sign-in)")
    quickstart_p.add_argument(
        "--cloud", action="store_true",
        help="Bring-your-own provider keys (OpenAI/Anthropic/DeepSeek) instead of enrolling; "
             "no device flow, no fleet registration")
    quickstart_p.add_argument(
        "--inference-url", default="auto",
        help="Passed to `adk enroll` (default: auto-probe the local inference ladder)")
    quickstart_p.add_argument(
        "--node-class", choices=["phone", "laptop", "desktop", "deck", "spark", "sovereign"],
        default=None,
        help="Passed to `adk enroll` (default: laptop)")

    # adk quickstart-local — local-only inference quickstart
    quickstart_local_p = sub.add_parser(
        "quickstart-local",
        help="Local inference quickstart (no cloud required)"
    )
    quickstart_local_p.add_argument(
        "--backend",
        choices=["auto", "aithercore", "llamacpp", "vllm", "bonsai"],
        default="auto",
        help="Inference backend (auto = detect best fit)"
    )
    quickstart_local_p.add_argument(
        "--model",
        help="Model name/ID (auto-detected when omitted)"
    )
    quickstart_local_p.add_argument(
        "--port",
        type=int,
        default=8209,
        help="Port for local inference endpoint (default: 8209)"
    )
    quickstart_local_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would happen without making changes"
    )
    quickstart_local_p.add_argument("--api-key", help="AITHER_API_KEY")

    # adk backup — export all ~/.aither/ data
    backup_p = sub.add_parser("backup", help="Backup all agent data (memory, graphs, config)")
    backup_p.add_argument("-o", "--output", help="Output file path (default: aither-backup-<timestamp>.tar.gz)")

    # adk patterns — Fabric-shaped prompt patterns (<name>/system.md), run on stdin/file.
    # Parser and handler live in adk/patterns.py so this file gains three lines.
    try:
        from adk.patterns import add_patterns_parser
        add_patterns_parser(sub)
    except ImportError as _exc:  # a partial install must not take `adk --help` down
        import logging as _logging
        _logging.getLogger("adk.cli").warning("adk patterns unavailable: %s", _exc)

    # adk spec — spec-driven change workflow (specflow toolpack: proposal -> delta
    # specs -> tasks -> archive). Parser and handler live in the pack.
    try:
        from adk.toolpacks.specflow.cli import add_spec_parser
        add_spec_parser(sub)
    except ImportError as _exc:
        import logging as _logging
        _logging.getLogger("adk.cli").warning("adk spec unavailable: %s", _exc)

    # adk embed / kb / memory — thin clients over the TENANT platform (Genesis
    # /embeddings/* and /external/memory/*). Parser and handlers: adk/cloud_memory.py.
    try:
        from adk.cloud_memory import add_cloud_memory_parsers
        add_cloud_memory_parsers(sub)
    except ImportError as _exc:
        import logging as _logging
        _logging.getLogger("adk.cli").warning("adk embed/kb/memory unavailable: %s", _exc)

    # adk ingest — manually ingest files into knowledge graph
    ingest_p = sub.add_parser("ingest", help="Ingest files into the agent's knowledge graph")
    ingest_p.add_argument("path", nargs="?", default=".", help="File or directory to ingest")
    ingest_p.add_argument("--agent", default="default", help="Agent name for the graph")
    ingest_p.add_argument("--brain", action="store_true",
                         help="Enable sync to CompanyBrain hub (default: local only)")
    ingest_p.add_argument("--brain-url", default="",
                         help="Override brain hub URL (default: from env/config)")
    ingest_p.add_argument("--classification", default="internal",
                         choices=["public", "internal", "confidential", "restricted"],
                         help="Classification level for ingested content (default: internal)")
    ingest_p.add_argument("--chunk-size", type=int, default=2000,
                         help="Bytes per chunk (default: 2000)")
    ingest_p.add_argument("--chunk-overlap", type=int, default=200,
                         help="Overlap bytes between chunks (default: 200)")
    ingest_p.add_argument("--workspace", default="default",
                         help="Workspace ID for brain sync (default: default)")
    ingest_p.add_argument("--skip-embeddings", action="store_true",
                         help="Store chunks without computing embeddings")
    ingest_p.add_argument("--dry-run", action="store_true",
                         help="Print what would be ingested without persisting")

    # adk kb query|list, adk embed — read back what `adk ingest` stored
    from adk.cli_knowledge import register as _register_knowledge_verbs
    _register_knowledge_verbs(sub)

    # adk rea status|toolchain|profiles|clean-room — REA reverse-engineering & clean-room loop
    try:
        from adk.cli_rea import register as _register_rea_verbs
        _register_rea_verbs(sub)
    except ImportError:
        pass

    # adk tenant watch -- a folder on this PC feeds the company app's documents
    from adk.tenant_watch import register as _register_tenant_verbs
    _register_tenant_verbs(sub)

    # adk feedback send|flush|status|on|off -- feedback + crash reports to the company app
    from adk.support_report import register as _register_support_verbs
    _register_support_verbs(sub)

    # adk doctor — system health checks
    doctor_p = sub.add_parser(
        "doctor", help="Check system health (Python, GPU, LLM backends, API keys)")
    doctor_p.add_argument("--all", action="store_true",
                          help="Show every failing check and each check's full output")

    # adk gobbonet — run the GobboNet UI with keyless search, in one command
    gobbo_p = sub.add_parser(
        "gobbonet",
        help="Run GobboNet with keyless web search (clones the UI if needed)",
    )
    gobbo_p.add_argument("--ui", help="existing GobboNet checkout (default: find or clone)")
    gobbo_p.add_argument("--port", type=int, default=11434)
    gobbo_p.add_argument("--host", default="127.0.0.1")
    gobbo_p.add_argument("--no-open", action="store_true", help="do not open a browser")
    gobbo_p.add_argument("--setup-model", action="store_true",
                         help="install llama.cpp + a model sized to this machine")
    gobbo_p.add_argument("--backend",
                         help="pin an OpenAI-compatible server (e.g. http://127.0.0.1:8000)")
    gobbo_p.add_argument("--plain", action="store_true",
                         help="passthrough chat instead of the adk agent loop")

    # adk gateway — multi-channel agent gateway
    gateway_p = sub.add_parser("gateway", help="Run agent across messaging platforms")
    gateway_p.add_argument("-a", "--agent", default="assistant", help="Agent identity (default: assistant)")
    gateway_p.add_argument("--telegram", action="store_true", help="Enable Telegram (TELEGRAM_BOT_TOKEN)")
    gateway_p.add_argument("--discord", action="store_true", help="Enable Discord (DISCORD_BOT_TOKEN)")
    gateway_p.add_argument("--slack", action="store_true", help="Enable Slack (SLACK_BOT_TOKEN + SLACK_APP_TOKEN)")
    gateway_p.add_argument("--webhook", action="store_true", help="Enable webhook endpoint")
    gateway_p.add_argument("--webhook-port", type=int, default=9000, help="Webhook port (default: 9000)")

    # adk cron — cron scheduler
    cron_p = sub.add_parser("cron", help="Manage scheduled tasks")
    cron_sub = cron_p.add_subparsers(dest="cron_command")
    cron_sub.add_parser("list", help="List scheduled jobs")
    cron_add_p = cron_sub.add_parser("add", help="Add a cron job")
    cron_add_p.add_argument("expression", help="Cron expression (e.g. '0 9 * * *')")
    cron_add_p.add_argument("task_name", help="Task name / description")
    cron_rm_p = cron_sub.add_parser("remove", help="Remove a cron job")
    cron_rm_p.add_argument("name", help="Job name to remove")

    # adk skills — skill management
    skills_p = sub.add_parser(
        "skills", help="Skills: learned (saved prompts) and installable (awskills)")
    skills_sub = skills_p.add_subparsers(dest="skills_command")
    skills_sub.add_parser("list", help="Learned skills and installed skills")
    skills_search_p = skills_sub.add_parser(
        "search", help="Search learned skills and the installable awskills shelf")
    skills_search_p.add_argument("query", help="Search query")
    skills_search_p.add_argument("--json", dest="json_output", action="store_true",
                                 help="One JSON object on stdout")
    skills_sub.add_parser("export", help="Export skills in agentskills.io format")
    for _verb, _help in (("install", "Install an awskills skill into a harness skills dir"),
                         ("update", "Re-install an installed skill from the shelf"),
                         ("remove", "Remove a skill adk installed")):
        _sp = skills_sub.add_parser(_verb, help=_help)
        _sp.add_argument("name", help="Skill name (e.g. acp-drive), or a third-party "
                                      "hermes:<owner>/<repo>/<skill> / "
                                      "agentskills:<owner>/<repo>/<path>")
        _sp.add_argument("--json", dest="json_output", action="store_true",
                         help="One JSON object on stdout")
        if _verb == "install":
            _sp.add_argument("--allow-community", action="store_true",
                             help="Install a third-party skill nobody at Aitherium reviewed")
        if _verb != "remove":
            _sp.add_argument("--target", default="claude",
                             choices=["claude", "project", "adk"],
                             help="claude = ~/.claude/skills (Claude Code and awsh), "
                                  "project = ./.claude/skills, adk = ~/.aither/skills")

    # adk addon — self-hosted addon management
    # `component`/`components` are ALIASES, not a second implementation: an addon
    # manifest IS the component declaration every host reads (2026-09-06).
    addon_p = sub.add_parser(
        "addon", aliases=["component", "components"],
        help="Manage self-hosted addons / components (Qdrant, RAG, awgym, awdesk, ...)",
    )
    addon_sub = addon_p.add_subparsers(dest="addon_command")
    addon_sub.add_parser("list", help="Show available addons + status")
    addon_enable_p = addon_sub.add_parser("enable", help="Pull image, start container, register with portal")
    addon_enable_p.add_argument("addon_id", help="Addon ID to enable (e.g. qdrant, knowledge-rag)")
    addon_enable_p.add_argument("--endpoint", help="Endpoint URL (for external type addons)")
    addon_disable_p = addon_sub.add_parser("disable", help="Stop container, deregister")
    addon_disable_p.add_argument("addon_id", help="Addon ID to disable")
    addon_status_p = addon_sub.add_parser("status", help="Health + metrics for addons")
    addon_status_p.add_argument("addon_id", nargs="?", help="Specific addon (default: all)")
    addon_logs_p = addon_sub.add_parser("logs", help="Tail container logs")
    addon_logs_p.add_argument("addon_id", help="Addon ID")
    addon_logs_p.add_argument("--lines", type=int, default=100, help="Number of log lines (default: 100)")
    addon_sub.add_parser("update", help="Pull latest images for all enabled addons")

    # adk install — install agent packs and extensions
    install_p = sub.add_parser("install", help="Install an agent pack (e.g. adk install pack:openclaw)")
    install_p.add_argument(
        "target", nargs="?", default=None,
        help="'list', 'pack:<name>', or a pack name (openclaw, hermes, claude-code)",
    )

    # adk packs — alias for list
    sub.add_parser("packs", help="List available agent packs")

    # adk teleport — bidirectional sovereign agent migration (Local <-> Mesh <-> Cloud)
    tp_p = sub.add_parser("teleport", help="Bidirectional sovereign agent migration (pack, inspect, unpack, push, pull)")
    tp_sub = tp_p.add_subparsers(dest="teleport_command")
    tp_pack = tp_sub.add_parser("pack", help="Pack portable agent state (memory, skills, wakes, soul) with secret stripping")
    tp_pack.add_argument("--source", help="Source agent directory (default: ~/.aither)")
    tp_pack.add_argument("-o", "--out", help="Output .awtp.tar.gz bundle path")
    tp_pack.add_argument("--agent", default="aither", help="Agent name recorded in manifest")
    tp_pack.add_argument("--no-skills", action="store_true", help="Exclude skills/")
    tp_pack.add_argument("--no-wakes", action="store_true", help="Exclude awrise wakes/schedules")
    tp_pack.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    tp_insp = tp_sub.add_parser("inspect", help="Verify SHA-256 digests and secret hygiene of a teleport bundle")
    tp_insp.add_argument("bundle", help="Path to .awtp.tar.gz bundle")
    tp_insp.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    tp_unp = tp_sub.add_parser("unpack", help="Verify and unpack a teleport bundle onto this machine")
    tp_unp.add_argument("bundle", help="Path to .awtp.tar.gz bundle")
    tp_unp.add_argument("--target", help="Target directory (default: ~/.aither)")
    tp_unp.add_argument("--force", action="store_true", help="Overwrite existing files")
    tp_unp.add_argument("--dry-run", action="store_true", help="Verify and preview without writing")
    tp_unp.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    tp_push = tp_sub.add_parser("push", help="Push a bundle to a mesh peer (ssh://), cloud URL (https://), or path")
    tp_push.add_argument("bundle", help="Local .awtp.tar.gz bundle path")
    tp_push.add_argument("dest", help="Destination (ssh://user@host/path, https://..., or local path)")
    tp_push.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    tp_pull = tp_sub.add_parser("pull", help="Pull a bundle from a mesh peer (ssh://), cloud URL (https://), or path")
    tp_pull.add_argument("src", help="Source (ssh://user@host/path, https://..., or local path)")
    tp_pull.add_argument("-o", "--out", help="Local bundle destination path")
    tp_pull.add_argument("--unpack", action="store_true", help="Immediately verify and unpack after pulling")
    tp_pull.add_argument("--target", help="Target directory when --unpack is set (default: ~/.aither)")
    tp_pull.add_argument("--force", action="store_true", help="Overwrite existing files when --unpack is set")
    tp_pull.add_argument("--json", dest="json_output", action="store_true", help="JSON output")

    # adk contribute — volunteer redacted harness logs/skills/tools/packs (opt-in,
    # default OFF), and teach the ARC world model (bundled arc-brainpack pack)
    contribute_p = sub.add_parser(
        "contribute",
        help="Volunteer redacted logs/skills/tools/packs (opt-in), or teach ARC",
    )
    contribute_sub = contribute_p.add_subparsers(dest="contribute_command")
    for _verb, _help in (("on", "Opt in (all categories, or the ones named)"),
                         ("off", "Opt out (all categories, or the ones named)")):
        _c = contribute_sub.add_parser(_verb, help=_help)
        _c.add_argument("categories", nargs="*", default=[],
                        help="harness_logs, skills, tools, packs (default: all)")
        if _verb == "on":
            _c.add_argument("--licence", "--license", dest="licence", default=None,
                            help="train-only (default: we train on it, never share it), "
                                 "cc-by-4.0 (also open dataset, credited) or cc0-1.0 "
                                 "(public domain)")
            _c.add_argument("--credit", default=None,
                            help="Name to credit in open datasets (cc-by-4.0)")
    c_prev = contribute_sub.add_parser(
        "preview", help="Show the exact redacted payload an upload would send")
    c_prev.add_argument("--category", action="append", default=[],
                        help="Preview a category even if it is off (repeatable)")
    c_prev.add_argument("--limit", type=int, default=20, help="Items per category (default 20)")
    c_prev.add_argument("--json", action="store_true", help="Print the full payload as JSON")
    contribute_sub.add_parser(
        "delete", help="Opt out of everything and request removal of what was sent")
    contribute_sub.add_parser("upload", help="Send consented, redacted items now")
    contribute_sub.add_parser(
        "register", help="Mint a free wallet + contributor token (idempotent)")
    c_play = contribute_sub.add_parser(
        "play", help="Play ARC games and stream every transition (needs: pip install 'awdk[arc]')")
    c_play.add_argument("games", nargs="*", default=[],
                        help="ARC game ids (default: a starter set)")
    c_play.add_argument("-n", "--steps", type=int, default=200,
                        help="Max transitions per game (default 200)")
    contribute_sub.add_parser(
        "status", help="Your consent per category, then ARC accepted count + quota")
    c_lb = contribute_sub.add_parser("leaderboard", help="Who has taught it the most")
    c_lb.add_argument("--limit", type=int, default=20, help="Rows to show (default 20)")
    contribute_sub.add_parser("solo", help="Print the one-command self-host (train YOUR own model)")

    # adk pack — tool pack management
    pack_p = sub.add_parser(
        "pack", help="Manage ToolPack extensions (list, search, install, enable, remove, info)")
    pack_sub = pack_p.add_subparsers(dest="pack_command")
    pack_sub.add_parser("list", help="List available and installed packs")
    pack_search_p = pack_sub.add_parser("search", help="Search packs by name, description, or tags")
    pack_search_p.add_argument("query", nargs="?", default="",
                               help="Search query (empty: every add-on)")
    pack_search_p.add_argument("--registry-url", dest="registry_url", default=None,
                               help="Signed registry.json URL (default: AITHER_PACK_REGISTRY_URL)")
    pack_search_p.add_argument("--public-key", dest="public_key", default=None,
                               help="Expected awseal Ed25519 public key hex")
    pack_search_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    pack_install_p = pack_sub.add_parser(
        "install", help="Install a pack (<org>/<pack> from signed registry, "
                        "community:<listing-id>, or a local <path>.tar.gz)")
    pack_install_p.add_argument("pack_id",
                                help="Remote slug (<org>/<pack>, e.g. aitherium/smb-invoicing), "
                                     "Pack ID (awpack/Library/awnode ext), "
                                     "<kind>:<id>, community:<listing-id>, or a .tar.gz bundle path")
    pack_install_p.add_argument("--registry-url", dest="registry_url", default=None,
                                help="Signed registry.json URL (default: AITHER_PACK_REGISTRY_URL)")
    pack_install_p.add_argument("--public-key", dest="public_key", default=None,
                                help="Expected awseal Ed25519 public key hex")
    pack_install_p.add_argument("--dest", dest="dest", default=None,
                                help="Install root directory (default: ~/.aitheros/packs)")
    pack_install_p.add_argument("--allow-community", action="store_true",
                                help="Install a community pack nobody at Aitherium reviewed")
    pack_install_p.add_argument("--replace", action="store_true",
                                help="Replace an installed copy (what update does)")
    pack_install_p.add_argument("--json", dest="json_output", action="store_true",
                                help="One JSON object on stdout")
    pack_sync_p = pack_sub.add_parser(
        "sync", help="Install every entitled pack not already present (license-driven)")
    pack_sync_p.add_argument("--dry-run", "-n", action="store_true",
                             help="Preview what would be installed without installing")
    pack_buy_p = pack_sub.add_parser(
        "buy", help="Autonomously buy a pack with Aitherium credits (no Stripe)")
    pack_buy_p.add_argument("pack_id", help="Listing id to buy")
    pack_buy_p.add_argument("--token", default="", help="Negotiation token (agreed price)")
    pack_buy_p.add_argument("--install", action="store_true", help="Run pack sync after buying")
    pack_neg_p = pack_sub.add_parser(
        "negotiate", help="Haggle with the seller Broker for a better price")
    pack_neg_p.add_argument("pack_id", help="Listing id to negotiate")
    pack_neg_p.add_argument("--offer", type=int, required=True, help="Your offer in Aitherium credits")
    pack_neg_p.add_argument("--why", default="", help="Optional rationale for the Broker")
    pack_enable_p = pack_sub.add_parser(
        "enable", help="Enable a pack (installs bundle/id when missing and syncs schedules)")
    pack_enable_p.add_argument(
        "pack_id", help="Pack ID, local .tar.gz bundle, or pack directory to enable")
    pack_enable_p.add_argument("--allow-community", action="store_true",
                               help="Allow installing a community pack first")
    pack_disable_p = pack_sub.add_parser(
        "disable", help="Disable an enabled pack and its declarative schedules")
    pack_disable_p.add_argument("pack_id", help="Pack ID to disable")
    pack_remove_p = pack_sub.add_parser("remove", help="Remove an installed pack")
    pack_remove_p.add_argument("pack_id", help="Pack ID to remove")
    pack_remove_p.add_argument("--json", dest="json_output", action="store_true",
                               help="One JSON object on stdout")
    pack_update_p = pack_sub.add_parser("update", help="Update one or all installed packs")
    pack_update_p.add_argument("pack_id", nargs="?", help="Pack ID to update (omit for all)")
    pack_export_p = pack_sub.add_parser("export", help="Export offline bundle (.tar.gz)")
    pack_export_p.add_argument("pack_ids", help="Comma-separated pack IDs")
    pack_export_p.add_argument("-o", "--output", default=".", help="Output directory")
    pack_info_p = pack_sub.add_parser("info", help="Show pack details")
    pack_info_p.add_argument("pack_id", help="Pack ID to inspect")
    # adk pack show|apply -- the ONE v2 manifest model (lib/packs/manifest.py).
    # `show` reads the synthesized v2 view of ANY legacy shape; `apply` resolves
    # a logical collection and, in Phase 1, only prints (dry-run).
    pack_show_p = pack_sub.add_parser(
        "show", help="Show the v2 (aither.pack/v2) view of a pack: kind, "
                     "distribution, provides, facets, requires")
    pack_show_p.add_argument("pack_id", help="Pack ID (or a manifest path)")
    pack_apply_p = pack_sub.add_parser(
        "apply", help="Resolve a collection (Phase 1: dry-run only)")
    pack_apply_p.add_argument("collection", help="Collection id or path, e.g. osint-intel")
    pack_apply_p.add_argument("--dry-run", action="store_true",
                              help="Required in this phase: print tools grouped by "
                                   "gate + the mount list, change nothing")
    pack_apply_p.add_argument("--json", dest="json_output", action="store_true",
                              help="One JSON object on stdout")
    pack_customize_p = pack_sub.add_parser("customize", help="Customize installed pack (system_prompt, capabilities, domains)")
    pack_customize_p.add_argument("pack_id", help="Pack name to customize")
    pack_customize_p.add_argument("--system-prompt", help="Override system prompt")
    pack_customize_p.add_argument("--system-prompt-file", help="Load system prompt from file")
    pack_customize_p.add_argument("--capabilities", help="Override capabilities (comma-separated)")
    pack_customize_p.add_argument("--show", action="store_true", help="Show current spec")

    # adk pack import — import external agents (e.g., Eve agents)
    pack_import_p = pack_sub.add_parser("import", help="Import an external agent (e.g., Eve) to AitherADK pack")
    pack_import_p.add_argument("agent_path", help="Path to agent directory (must have .compiled-manifest.json)")

    # adk pack new|validate|dev|build -- the AUTHOR half (adk/pack_author.py)
    pack_new_p = pack_sub.add_parser(
        "new", help="Scaffold a working tool pack (manifest, tool, test, README)")
    pack_new_p.add_argument("pack_id", help="Namespaced id, e.g. yourname.weather")
    pack_new_p.add_argument("--dest", default=".", help="Parent directory (default: .)")
    pack_new_p.add_argument("--author", default="", help="Author shown in the manifest")
    pack_val_p = pack_sub.add_parser(
        "validate", help="Static checks on a pack folder -- imports nothing")
    pack_val_p.add_argument("pack_dir", help="Pack directory")
    pack_val_p.add_argument("--first-party", action="store_true",
                            help="Allow reserved namespaces")
    pack_dev_p = pack_sub.add_parser(
        "dev", help="Load a pack through the real loader and list its tools")
    pack_dev_p.add_argument("pack_dir", help="Pack directory")
    pack_build_p = pack_sub.add_parser(
        "build", help="Reproducible .tar.gz + .sha256 ready to publish")
    pack_build_p.add_argument("pack_dir", help="Pack directory")
    pack_build_p.add_argument("-o", "--output", default=None,
                              help="Output directory (default: <pack>/dist)")
    pack_keygen_p = pack_sub.add_parser(
        "keygen", help="Ed25519 signing keypair for pack releases (private key, mode 600)")
    pack_keygen_p.add_argument("-o", "--output", default=None,
                               help="Key directory (default: ~/.aither)")
    pack_sign_p = pack_sub.add_parser(
        "sign", help="Build if needed, then sign the bundle (.sig sidecar)")
    pack_sign_p.add_argument("pack_dir", help="Pack directory or an existing .tar.gz")
    pack_sign_p.add_argument("--key", default=None,
                             help="Private key file (default: ~/.aither/pack-signing.key)")
    pack_sign_p.add_argument("-o", "--output", default=None,
                             help="Where to build/sign (default: <pack>/dist)")
    pack_verify_p = pack_sub.add_parser(
        "verify", help="Check a bundle against its .sig before installing it")
    pack_verify_p.add_argument("bundle", help="Path to the .tar.gz")
    pack_verify_p.add_argument("--public-key", dest="public_key", default=None,
                               help="Public key as hex (default: AITHER_PACK_PUBLIC_KEY)")
    pack_pub_p = pack_sub.add_parser(
        "publish", help="Build, submit and upload a pack to the community marketplace")
    pack_pub_p.add_argument("pack_dir", help="Pack directory")
    pack_pub_p.add_argument("--kind", default="tool",
                            help="Listing kind: tool, skill, mcp, agent, plugin, ... "
                                 "(default tool)")
    pack_pub_p.add_argument("--summary", default=None, help="One-line summary (default: manifest)")
    pack_pub_p.add_argument("--one-time-cents", type=int, default=0,
                            help="One-time price in cents (default 0 = free)")
    pack_pub_p.add_argument("--subscription-cents", type=int, default=0,
                            help="Monthly price in cents (default 0)")
    pack_pub_p.add_argument("-o", "--output", default=None, help="Build output directory")
    pack_pub_p.add_argument("--registry-out", dest="registry_out", default=None,
                            help="Build & awseal-sign directly into a registry directory (registry.json + bundles/)")
    pack_pub_p.add_argument("--org", default="aitherium",
                            help="Publisher org slug for --registry-out (default: aitherium)")
    pack_pub_p.add_argument("--base-url", dest="base_url",
                            default="https://developer.aitherium.com/api/packs/bundles",
                            help="Bundle download base URL for --registry-out")
    pack_pub_p.add_argument("--key", default=None,
                            help="awseal Ed25519 private key path for --registry-out")
    pack_pub_p.add_argument("--dry-run", action="store_true", help="Build only; submit nothing")

    # adk fleet — create & manage agents across runtimes (local | managed | hosted | cloud-run)
    fleet_p = sub.add_parser("fleet", help="Create & manage a fleet of agents (local | managed | hosted | cloud-run)")
    fleet_sub = fleet_p.add_subparsers(dest="fleet_command")
    # `adk fleet sleep|wake|critical` -- the MACHINE fleet's verbs (fleet_verbs.py), beside
    # the agent-fleet verbs; `adk gpu status|sleep|wake` is registered with fleet-host below.
    from adk.commands.fleet_verbs import register_fleet_verbs as _register_fleet_verbs
    _register_fleet_verbs(fleet_sub)
    from adk.lan_discovery import register_fleet_scan as _register_fleet_scan
    _register_fleet_scan(fleet_sub)
    fleet_create_p = fleet_sub.add_parser("create", help="Create an agent in a runtime")
    fleet_create_p.add_argument("name", help="Agent name")
    fleet_create_p.add_argument("--runtime", "-r", default="local",
                                choices=["local", "managed", "hosted", "cloud-run"],
                                help="Where the agent runs (default: local)")
    fleet_create_p.add_argument("--pack", default="", help="Pack/identity to run (e.g. an eve-import id)")
    fleet_create_p.add_argument("--port", type=int, default=8080, help="Local runtime port")
    fleet_create_p.add_argument("--mcp-url", dest="mcp_url", default="", help="Gateway MCP url (managed)")
    fleet_create_p.add_argument("--model", default="", help="Model override (managed)")
    fleet_create_p.add_argument("--agent-id", dest="agent_id", default="",
                                help="Existing agent BINDING id to deploy (managed); "
                                     "default: the tenant's primary binding")
    fleet_create_p.add_argument("--preset", default="",
                                help="hosted placement preset: all-local | local-loop-rented-brain | "
                                     "hosted | all-cloud (hosted runtime only)")
    for _plane in ("brain", "loop", "hands"):
        fleet_create_p.add_argument(f"--{_plane}", default="", choices=["", "local", "rented", "cloud"],
                                    help=f"{_plane} placement override (hosted runtime only)")
    fleet_create_p.add_argument("--image", default="", help="OCI image for a hosted instance")
    fleet_create_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    fleet_list_p = fleet_sub.add_parser("list", help="List fleet members")
    fleet_list_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    fleet_status_p = fleet_sub.add_parser("status", help="Refresh & show one member's status")
    fleet_status_p.add_argument("member_id", help="Fleet member id")
    fleet_status_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    fleet_rm_p = fleet_sub.add_parser("rm", help="Remove a member (teardown + drop record)")
    fleet_rm_p.add_argument("member_id", help="Fleet member id")
    fleet_connect_p = fleet_sub.add_parser("connect-local", help="Register this machine's local agent MCP endpoint with the gateway (bidirectional)")
    fleet_connect_p.add_argument("agent_name", help="Name/identifier for the local agent")
    fleet_connect_p.add_argument("mcp_url", help="Public URL where the local agent's MCP is reachable")
    fleet_connect_p.add_argument("--token", default=None,
                                 help="Bearer the MCP server enforces (default: AITHER_MCP_KEY); "
                                      "stored in the vault, never echoed")
    fleet_connect_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    fleet_applypack_p = fleet_sub.add_parser(
        "apply-pack", help="Push+enable a bundled pack on a mesh agent (no SSH; 'self' = this node)")
    fleet_applypack_p.add_argument("agent", help="Agent name (or 'self' for this node)")
    fleet_applypack_p.add_argument("pack", help="Bundled pack name")

    # adk instance — an Aitherium Instance: a long-lived, singleton, addressable agent
    # runtime on the platform fleet (the "Cloud Run instance" primitive). Thin over
    # Genesis /v1/instances; every verb prints what the gateway actually said.
    inst_p = sub.add_parser(
        "instance", help="Create & manage Aitherium Instances (always-on agent with a stable URL)")
    inst_sub = inst_p.add_subparsers(dest="instance_command")
    inst_create = inst_sub.add_parser("create", help="Create an instance (admin of your tenant)")
    inst_create.add_argument("name", help="Instance name (a-z, 0-9, hyphens; becomes the hostname)")
    inst_create.add_argument("--preset", default="hosted",
                             help="all-local | local-loop-rented-brain | hosted | all-cloud")
    for _plane in ("brain", "loop", "hands"):
        inst_create.add_argument(f"--{_plane}", default="", choices=["", "local", "rented", "cloud"],
                                 help=f"{_plane} placement override")
    inst_create.add_argument("--image", default="", help="OCI image (default: the aitherd image)")
    inst_create.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                             help="Environment for the loop (repeatable)")
    inst_create.add_argument("--json", dest="json_output", action="store_true")
    inst_list = inst_sub.add_parser("list", help="List your tenant's instances")
    inst_list.add_argument("--json", dest="json_output", action="store_true")
    for verb, help_text in (("status", "Show one instance"),
                            ("connect", "Print how to reach an instance"),
                            ("stop", "Stop the loop (hostname + record kept; meter stops)"),
                            ("start", "Re-create the loop of a stopped instance"),
                            ("rm", "Destroy: loop, hostname, meter")):
        vp = inst_sub.add_parser(verb, help=help_text)
        vp.add_argument("instance_id", help="Instance id (inst-...)")
        vp.add_argument("--json", dest="json_output", action="store_true")

    # adk desk — interact with awdesk bridge (127.0.0.1:47931)
    desk_p = sub.add_parser("desk", help="Interact with awdesk bridge: send commands, view history")
    desk_sub = desk_p.add_subparsers(dest="desk_command")
    desk_cmd_p = desk_sub.add_parser("command", help="Send a command to the desktop")
    desk_cmd_p.add_argument("text", help="Command text to send")
    desk_cmd_p.add_argument("--poll", action="store_true", help="Wait for the reply (default: return immediately)")
    desk_cmd_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    desk_hist_p = desk_sub.add_parser("history", help="Show recent commands and replies")
    desk_hist_p.add_argument("-n", "--limit", type=int, default=20, help="Number of items to show (default: 20)")
    desk_hist_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    # `adk desk fleet <verb>` -- the machine fleet (containers/GPU), NOT `adk fleet`,
    # which manages a fleet of AGENTS and already owns `status`/`list`/`rm`.
    desk_fleet_p = desk_sub.add_parser(
        "fleet", help="Machine fleet via the desk bridge: status | down | up | gaming | resume | adopt | panel")
    desk_fleet_p.add_argument("verb", choices=("status", "down", "up", "gaming", "resume", "adopt", "panel"))
    desk_fleet_p.add_argument("--yes", "-y", action="store_true", help="skip the confirm on down/gaming")
    desk_fleet_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    # `adk desk desktop <surface>` -- the two desktop surfaces awdesk can raise:
    # overlay = the aitherium.com Living Desktop over the Windows desktop,
    # app = the full AitherDesktop window, status = which are open.
    desk_desktop_p = desk_sub.add_parser(
        "desktop", help="Desktop surfaces via awdesk: overlay | app | status")
    desk_desktop_p.add_argument("surface", nargs="?", default="status",
                                choices=("overlay", "app", "status"))
    desk_desktop_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    # `adk desk commands` / `adk desk run <id>` -- the desk's palette rows (snip, record,
    # audio, draw, orb ...) by name, the same ids the tray and Ctrl+K palette run.
    desk_cmds_p = desk_sub.add_parser("commands", help="List the desk's commands (palette rows)")
    desk_cmds_p.add_argument("filter", nargs="?", default="", help="Substring to filter ids/labels")
    desk_cmds_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    desk_run_p = desk_sub.add_parser("run", help="Run one desk command by id (see `adk desk commands`)")
    desk_run_p.add_argument("id", help="Command id, e.g. snip.region, record.screen")
    desk_run_p.add_argument("arg", nargs="?", default=None, help="Optional argument")
    desk_run_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")
    desk_gate_p = desk_sub.add_parser(
        "gate", help="Permissioned remote desktop access gate (on | off | status, Decision Card enforced)")
    desk_gate_p.add_argument("gate_verb", nargs="?", default="status", choices=("on", "off", "status"))
    desk_gate_p.add_argument("--allow-peer", action="append", default=[], help="Allow a specific mesh peer node_id")
    desk_gate_p.add_argument("--deny-peer", action="append", default=[], help="Remove a peer node_id from allowlist")
    desk_gate_p.add_argument("--allow-cmd", action="append", default=[], help="Allow command glob (e.g. snip.*)")
    desk_gate_p.add_argument("--require-card", action="store_true", help="Require Decision Card approval (default)")
    desk_gate_p.add_argument("--no-card", action="store_true", help="Allow paired peers without Decision Card")
    desk_gate_p.add_argument("--config", help="Override desk_gate.yaml path")
    desk_gate_p.add_argument("--json", dest="json_output", action="store_true", help="JSON output")

    # adk support — help and community links
    sub.add_parser("support", help="Get help — Discord, GitHub, docs")

    # adk explore — browse marketplace catalog
    explore_p = sub.add_parser("explore", help="Browse packs, agents, and skills in the Aitherium marketplace")
    explore_p.add_argument("category", nargs="?", default="all",
                           help="Filter: agents, tools, skills, grid, all (default: all)")
    explore_p.add_argument("--free", action="store_true", help="Show only free packs")

    # adk upgrade — open checkout page
    upgrade_p = sub.add_parser("upgrade", help="Open upgrade/checkout page for a pack or plan")
    upgrade_p.add_argument("target", nargs="?", default="",
                           help="Pack ID or plan: managed, setup, grid, demiurge, pro")

    # adk soul — SOUL.md import/export
    soul_p = sub.add_parser("soul", help="Import/export SOUL.md identity files")
    soul_sub = soul_p.add_subparsers(dest="soul_command")
    soul_import_p = soul_sub.add_parser("import", help="Import a SOUL.md file")
    soul_import_p.add_argument("path", help="Path to SOUL.md file")
    soul_export_p = soul_sub.add_parser("export", help="Export identity as SOUL.md")
    soul_export_p.add_argument("name", help="Identity name to export")

    # adk doc — encrypted document storage
    doc_p = sub.add_parser("doc", help="Manage encrypted documents (upload, list, download, delete)")
    doc_sub = doc_p.add_subparsers(dest="doc_command")
    doc_upload_p = doc_sub.add_parser("upload", help="Upload and encrypt a document")
    doc_upload_p.add_argument("path", help="Path to document file")
    doc_upload_p.add_argument("--type", help="Document MIME type (optional, e.g. application/pdf)")
    doc_upload_p.add_argument("--gateway", help="Gateway/Genesis URL (default: http://localhost:8001)")
    doc_upload_p.add_argument("--api-key", help="API key (or set AITHER_API_KEY env var)")
    doc_list_p = doc_sub.add_parser("list", help="List your encrypted documents")
    doc_list_p.add_argument("--gateway", help="Gateway/Genesis URL (default: http://localhost:8001)")
    doc_list_p.add_argument("--api-key", help="API key (or set AITHER_API_KEY env var)")
    doc_get_p = doc_sub.add_parser("get", help="Download and decrypt a document")
    doc_get_p.add_argument("doc_id", help="Document UUID")
    doc_get_p.add_argument("-o", "--output", help="Output file path (required)")
    doc_get_p.add_argument("--gateway", help="Gateway/Genesis URL (default: http://localhost:8001)")
    doc_get_p.add_argument("--api-key", help="API key (or set AITHER_API_KEY env var)")
    doc_delete_p = doc_sub.add_parser("delete", help="Delete a document")
    doc_delete_p.add_argument("doc_id", help="Document UUID")
    doc_delete_p.add_argument("--gateway", help="Gateway/Genesis URL (default: http://localhost:8001)")
    doc_delete_p.add_argument("--api-key", help="API key (or set AITHER_API_KEY env var)")

    # adk mcp — MCP server (stdio for Claude Code, or config helper)
    mcp_p = sub.add_parser("mcp", help="MCP server, IDE setup, and cloud gateway connection")
    mcp_sub = mcp_p.add_subparsers(dest="mcp_command")
    mcp_serve_p = mcp_sub.add_parser("serve", help="Start stdio MCP server (for Claude Code)")
    mcp_serve_p.add_argument("-d", "--directory", default=".", help="Agent project directory")
    mcp_serve_p.add_argument("-p", "--port", type=int,
                             help="Print HTTP config for a running server instead of stdio")
    mcp_config_p = mcp_sub.add_parser("config", help="Print MCP client configuration")
    mcp_config_p.add_argument("-p", "--port", type=int, default=8080,
                              help="ADK server port (default: 8080)")
    mcp_config_p.add_argument("-m", "--mode", choices=["stdio", "http"], default="stdio",
                              help="Transport mode (default: stdio)")
    # adk mcp setup — generate IDE config for cloud or local MCP gateway
    mcp_setup_p = mcp_sub.add_parser("setup", help="Generate IDE config (.mcp.json) for MCP gateway")
    mcp_setup_p.add_argument("--mode", choices=["local", "remote"], default="local",
                             help="local = Docker gateway (8182), remote = mcp.aitherium.com")
    mcp_setup_p.add_argument("--ide", choices=["claude-code", "cursor", "windsurf", "vscode"],
                             default="claude-code", help="Target IDE")
    mcp_setup_p.add_argument("--project-dir", default=".", help="Project directory for config file")
    mcp_setup_p.add_argument("--bake-token", action="store_true",
                             help="Bake auth token into headers (fallback for IDEs without OAuth)")
    # adk mcp node — lightweight local MCP server
    mcp_node_p = mcp_sub.add_parser("node", help="Start lightweight local MCP server")
    mcp_node_p.add_argument("--mode", choices=["proxy", "standalone"], default="proxy",
                            help="proxy = forward to cloud, standalone = local tools only")
    mcp_node_p.add_argument("-p", "--port", type=int, default=8182, help="Port (default: 8182)")
    # adk mcp status — check gateway connectivity
    mcp_sub.add_parser("status", help="Check MCP gateway connectivity and tier")
    # adk mcp sync-routed — wire routed AitherOS stdio bridge into all detected harnesses
    mcp_sync_p = mcp_sub.add_parser(
        "sync-routed",
        help="Configure routed AitherOS MCP (3 meta-tools) across all detected coding agents & IDEs",
    )
    mcp_sync_p.add_argument("--home", default="", help="Override user home directory")
    mcp_sync_p.add_argument("--repo", default="", help="Optional repo root containing .mcp.json")
    mcp_sync_p.add_argument("--python-exe", default="", help="Override Python executable for MCP commands")
    mcp_sync_p.add_argument("--bridge-script", default="", help="Override path to mcp_stdio_bridge.py")
    mcp_sync_p.add_argument("--awdelegate-script", default="", help="Override path to awdelegate.py")
    mcp_sync_p.add_argument("--targets", default="", help="Comma-separated subset of harnesses to update")
    mcp_sync_p.add_argument("--flat", action="store_true", help="Write flat bridge args without --routed")
    mcp_sync_p.add_argument("--win-style", action="store_true", help="Format paths for Windows host")
    mcp_sync_p.add_argument("--dry-run", action="store_true", help="Preview updates without writing")
    mcp_sync_p.add_argument("--json", action="store_true", help="Print JSON summary")

    # adk eval — MCP evaluation harness. Test tools and packs against a gateway.
    eval_p = sub.add_parser(
        "eval",
        help="Evaluate MCP tools and packs on a connected gateway",
    )
    eval_sub = eval_p.add_subparsers(dest="eval_command")
    eval_tools_p = eval_sub.add_parser(
        "tools", help="Evaluate all available tools"
    )
    eval_tools_p.add_argument(
        "--gateway", default="", help="MCP gateway URL (default: mcp.aitherium.com)"
    )
    eval_tools_p.add_argument(
        "--api-key", default="", help="API key (or set AITHER_API_KEY env var)"
    )
    eval_tools_p.add_argument(
        "--json", action="store_true", help="Output as JSON instead of human-readable"
    )
    eval_tools_p.add_argument(
        "--invoke", action="store_true", help="Smoke-invoke safe tools (slow)"
    )
    eval_pack_p = eval_sub.add_parser(
        "pack", help="Evaluate a specific pack's declared tools"
    )
    eval_pack_p.add_argument(
        "pack", help="Pack name or path"
    )
    eval_pack_p.add_argument(
        "--gateway", default="", help="MCP gateway URL"
    )
    eval_pack_p.add_argument(
        "--api-key", default="", help="API key"
    )
    eval_pack_p.add_argument(
        "--json", action="store_true", help="Output as JSON"
    )
    eval_sub.add_parser(
        "self-test", help="Run offline self-test (proves the harness can fail)"
    )
    from adk.commands.eval_arc import register_parser as _register_eval_arc
    _register_eval_arc(eval_sub)

    # adk acp — Agent Client Protocol. Two directions:
    #   serve    — expose an AitherOS agent to ACP editors (JetBrains/Zed/...).
    #   connect/ — drive an EXTERNAL ACP agent (claude-agent-acp, codex-acp, ...)
    #   prompt/    via the v2 client.
    #   list-sessions/config
    acp_p = sub.add_parser(
        "acp",
        help="Agent Client Protocol: serve an agent to ACP editors, or drive an external ACP agent",
    )
    acp_sub = acp_p.add_subparsers(dest="acp_command")
    acp_serve_p = acp_sub.add_parser(
        "serve", help="Serve an AitherOS agent over ACP stdio (the editor-facing entrypoint)"
    )
    acp_serve_p.add_argument(
        "--name", default="aither-agent", help="Agent name advertised in initialize"
    )
    acp_serve_p.add_argument(
        "--version", default="2.0.0", help="Agent version advertised in initialize"
    )
    acp_serve_p.add_argument(
        "--model", default=None, help="LLM model/backend for the served agent (default: auto-detect)"
    )
    # Terminal Auth (AUTHENTICATION.md): an ACP client re-launches the agent
    # with the authMethod's `args` instead of its normal ones. `aither-terminal`
    # advertises ["acp", "login"], so this subcommand MUST exist — a method
    # naming a command that is not there fails as "command not found" inside the
    # editor, where nobody sees it.
    acp_sub.add_parser(
        "login", help="Interactive AitherIdentity sign-in (ACP Terminal Auth entrypoint)"
    )
    acp_connect_p = acp_sub.add_parser(
        "connect", help="Connect to an external ACP agent and report its identity"
    )
    acp_connect_p.add_argument("--command", dest="agent_command", required=True, help="Command that starts the agent (e.g. claude)")
    acp_connect_p.add_argument("--arg", dest="arg", action="append", default=[], help="Agent argument (repeatable)")
    acp_prompt_p = acp_sub.add_parser(
        "prompt", help="Prompt an external ACP agent once and print its reply"
    )
    acp_prompt_p.add_argument("--command", dest="agent_command", required=True, help="Command that starts the agent (e.g. claude)")
    acp_prompt_p.add_argument("--arg", dest="arg", action="append", default=[], help="Agent argument (repeatable)")
    acp_prompt_p.add_argument("--timeout", type=float, default=2.0, help="Drain timeout for trailing updates")
    acp_prompt_p.add_argument("message", help="The prompt text")
    acp_ls_p = acp_sub.add_parser("list-sessions", help="List sessions of an external ACP agent")
    acp_ls_p.add_argument("--command", dest="agent_command", required=True, help="Command that starts the agent (e.g. claude)")
    acp_ls_p.add_argument("--arg", dest="arg", action="append", default=[], help="Agent argument (repeatable)")
    acp_config_p = acp_sub.add_parser(
        "config", help="Emit editor config that runs `adk acp serve` as an ACP agent"
    )
    acp_config_p.add_argument("ide", choices=["zed", "jetbrains", "vscode", "neovim"],
                              help="Target editor")
    acp_config_p.add_argument(
        "--command", dest="agent_command", default=None,
        help="Override the serve command embedded in the config "
             "(default: the running python + adk.cli acp serve)",
    )

    # adk shell — download/launch AitherShell interactive terminal
    shell_p = sub.add_parser("shell", help="Launch AitherShell interactive terminal")
    shell_p.add_argument("--install", action="store_true", help="Download/update the AitherShell binary")
    shell_p.add_argument("--api-url", dest="api_url", help="Backend URL (Genesis or ADK server)")
    shell_p.add_argument("--genesis", help="Legacy alias for --api-url")
    shell_p.add_argument("shell_args", nargs=argparse.REMAINDER, help="Arguments to pass to AitherShell")

    # adk platform — internal platform toolkit commands (merged from aither-platform)
    platform_p = sub.add_parser("platform", help="Internal platform toolkit (merged from aither-platform)")
    platform_p.add_argument("platform_args", nargs=argparse.REMAINDER, help="Platform subcommand args")

    # adk listen — real-time audio intelligence (audiobook, meeting, voice notes)
    listen_p = sub.add_parser("listen", help="Real-time audio intelligence — audiobook, meeting, voice notes")
    listen_sub = listen_p.add_subparsers(dest="listen_command")

    listen_audiobook_p = listen_sub.add_parser("audiobook", help="Audiobook companion — track characters, stats, spells")
    listen_audiobook_p.add_argument("title", nargs="?", default="", help="Book title")
    listen_audiobook_p.add_argument("--author", default="", help="Author name")
    listen_audiobook_p.add_argument("--genre", default="litrpg", choices=["litrpg", "fantasy", "scifi", "general"])
    listen_audiobook_p.add_argument("--backend", default="wasapi", choices=["wasapi", "pulse", "sounddevice", "file"])
    listen_audiobook_p.add_argument("--file", dest="audio_file", help="Audio file path (for file backend)")
    listen_audiobook_p.add_argument("--workspace", help="Auto-save to workspace ID")

    listen_meeting_p = listen_sub.add_parser("meeting", help="Meeting transcription — action items, decisions, key points")
    listen_meeting_p.add_argument("title", nargs="?", default="", help="Meeting title")
    listen_meeting_p.add_argument("--type", dest="meeting_type", default="meeting",
                                  choices=["meeting", "lecture", "interview", "brainstorm"])
    listen_meeting_p.add_argument("--participants", "-p", nargs="*", default=[], help="Participant names")
    listen_meeting_p.add_argument("--backend", default="wasapi", choices=["wasapi", "pulse", "sounddevice"])
    listen_meeting_p.add_argument("--workspace", help="Auto-save to workspace ID")

    listen_note_p = listen_sub.add_parser("note", help="Voice note — quick dictation with key point extraction")
    listen_note_p.add_argument("title", nargs="?", default="Voice Note", help="Note title")
    listen_note_p.add_argument("--backend", default="wasapi", choices=["wasapi", "pulse", "sounddevice"])
    listen_note_p.add_argument("--workspace", help="Auto-save to workspace ID")

    _ = listen_sub.add_parser("sessions", help="List active listening sessions")
    listen_stop_p = listen_sub.add_parser("stop", help="Stop a listening session")
    listen_stop_p.add_argument("session_id", help="Session ID (partial match supported)")

    listen_export_p = listen_sub.add_parser("export", help="Export session as markdown notes or transcript")
    listen_export_p.add_argument("session_id", help="Session ID")
    listen_export_p.add_argument("--format", dest="fmt", default="notes", choices=["notes", "transcript"])
    listen_export_p.add_argument("--output", "-o", help="Write to file instead of stdout")

    # adk sync — bidirectional file sync (AitherDrive)
    sync_p = sub.add_parser("sync", help="Sync local directory with AitherOS platform")
    sync_sub = sync_p.add_subparsers(dest="sync_action")
    sync_init_p = sync_sub.add_parser("init", help="Initialize sync root")
    sync_init_p.add_argument("directory", nargs="?", default=".", help="Directory to sync")
    sync_sub.add_parser("status", help="Show sync status (changed/new/deleted)")
    sync_sub.add_parser("push", help="Upload local changes to platform")
    sync_sub.add_parser("pull", help="Download remote changes")
    sync_sub.add_parser("watch", help="Auto-sync on file changes (requires watchdog)")
    sync_sub.add_parser("stop", help="Stop background watcher")
    sync_ignore_p = sync_sub.add_parser("ignore", help="Add ignore pattern")
    sync_ignore_p.add_argument("pattern", help="Glob pattern to ignore")
    sync_sub.add_parser("config", help="Show sync configuration")
    sync_packs_p = sync_sub.add_parser(
        "packs", help="Sync your workspace's agent/skill/tool packs and apps to this machine")
    from adk.sync.packs import add_arguments as _sync_packs_args
    _sync_packs_args(sync_packs_p)

    # adk train — training pipeline management
    train_p = sub.add_parser("train", help="Manage model training (launch, monitor, cancel)")
    train_sub = train_p.add_subparsers(dest="train_command")

    _ = train_sub.add_parser("status", help="Check training readiness and active runs")

    train_launch_p = train_sub.add_parser("launch", help="Launch a training run")
    train_launch_p.add_argument("--preset", "-p", default="nemotron-orchestrator-8b",
                                help="Model preset (default: nemotron-orchestrator-8b)")
    train_launch_p.add_argument("--gpu", "-g", default="auto",
                                choices=["auto", "local", "dgx", "vast.ai", "customer"],
                                help="GPU target (default: auto)")
    train_launch_p.add_argument("--epochs", type=int, default=2, help="Training epochs (default: 2)")
    train_launch_p.add_argument("--lora-r", type=int, default=32, help="LoRA rank (default: 32)")
    train_launch_p.add_argument("--max-price", type=float, default=0.50,
                                help="Max GPU price $/hr for cloud (default: 0.50)")
    train_launch_p.add_argument("--dataset", help="HuggingFace dataset URL or local path")
    train_launch_p.add_argument("--no-benchmark", action="store_true",
                                help="Skip auto-benchmarking after training")
    train_launch_p.add_argument("--auto-deploy", action="store_true",
                                help="Auto-deploy if benchmark passes")

    train_logs_p = train_sub.add_parser("logs", help="Stream training logs for a run")
    train_logs_p.add_argument("run_id", help="Training run ID (partial match supported)")
    train_logs_p.add_argument("--lines", type=int, default=100, help="Number of log lines")

    train_cancel_p = train_sub.add_parser("cancel", help="Cancel an active training run")
    train_cancel_p.add_argument("run_id", help="Training run ID to cancel")

    train_runs_p = train_sub.add_parser("runs", help="List recent training runs")
    train_runs_p.add_argument("--status", help="Filter by status (e.g. training, completed, failed)")

    train_register_gpu_p = train_sub.add_parser("register-gpu",
                                                help="Register your local GPU for training")
    train_register_gpu_p.add_argument("--host", default="localhost", help="SSH host (default: localhost)")
    train_register_gpu_p.add_argument("--port", type=int, default=22, help="SSH port (default: 22)")
    train_register_gpu_p.add_argument("--gpu-model", help="GPU model name (auto-detected if omitted)")
    train_register_gpu_p.add_argument("--vram", type=int, help="GPU VRAM in GB (auto-detected if omitted)")

    # adk workflow — Claude Code Workflow runs mirrored as expeditions
    from adk.cli_workflow_mirror import add_workflow_parser
    add_workflow_parser(sub)

    # adk jobs — manage background jobs and expeditions
    jobs_p = sub.add_parser(
        "jobs",
        help="Manage background jobs — LOCAL by default, --remote for the portal/cloud",
    )
    jobs_sub = jobs_p.add_subparsers(dest="jobs_command")
    # `--remote` on read/steer commands routes to genesis/portal expeditions;
    # without it they operate on the LOCAL job store (~/.aither/jobs.db).
    jobs_list_p = jobs_sub.add_parser("list", help="List jobs (local by default)")
    jobs_list_p.add_argument("--remote", action="store_true", help="List cloud expeditions instead")
    jobs_list_p.add_argument("--all", action="store_true", help="Show every job (default: top 5)")
    jobs_status_p = jobs_sub.add_parser("status", help="Show status of a job")
    jobs_status_p.add_argument("id", help="Job ID (local) or Expedition ID (--remote)")
    jobs_status_p.add_argument("--remote", action="store_true", help="Query the cloud expedition")
    jobs_status_p.add_argument("--all", action="store_true",
                               help="Show every expedition task (default: top 5)")
    jobs_steer_p = jobs_sub.add_parser("steer", help="Send a follow-up message to a job")
    jobs_steer_p.add_argument("id", help="Job/Expedition ID")
    jobs_steer_p.add_argument("message", help="Follow-up message")
    jobs_steer_p.add_argument("--remote", action="store_true", help="Steer the cloud expedition")
    jobs_hint_p = jobs_sub.add_parser("hint", help="Send an invisible hint to a job")
    jobs_hint_p.add_argument("id", help="Job/Expedition ID")
    jobs_hint_p.add_argument("message", help="Hint message")
    jobs_hint_p.add_argument("--remote", action="store_true", help="Hint the cloud expedition")
    jobs_watch_p = jobs_sub.add_parser("watch", help="Watch a cloud job's progress in real-time")
    jobs_watch_p.add_argument("id", help="Expedition ID")
    # ── LOCAL job engine (runs on THIS machine; no server required) ──
    jobs_run_p = jobs_sub.add_parser("run", help="Run a job locally in the FOREGROUND")
    jobs_run_p.add_argument("query", nargs="+", help="The task to run")
    jobs_run_p.add_argument("--agent", default="aither", help="Local agent persona")
    jobs_start_p = jobs_sub.add_parser("start", help="Start a local job in the BACKGROUND (detached)")
    jobs_start_p.add_argument("query", nargs="+", help="The task to run")
    jobs_start_p.add_argument("--agent", default="aither", help="Local agent persona")
    jobs_cancel_p = jobs_sub.add_parser("cancel", help="Cancel a running local job")
    jobs_cancel_p.add_argument("id", help="Local job ID")
    jobs_sync_p = jobs_sub.add_parser("sync", help="Sync a local job to/from the portal (opt-in)")
    jobs_sync_p.add_argument("direction", choices=["push", "pull"], help="push=mirror up, pull=refresh")
    jobs_sync_p.add_argument("id", help="Local job ID")
    # Hidden executor used by `start` to run the detached job body.
    jobs_exec_p = jobs_sub.add_parser("_exec", help=argparse.SUPPRESS)
    jobs_exec_p.add_argument("id", help="Local job ID to execute")

    # adk forge — dispatch agent tasks to Genesis /forge/dispatch
    forge_p = sub.add_parser("forge", help="Dispatch tasks to agent forge (Genesis)")
    forge_p.add_argument("task", help="Task description (quoted string)")
    forge_p.add_argument("--agent", default="demiurge",
                         help="Agent to dispatch to (default: demiurge)")
    forge_p.add_argument("--effort", type=int, default=5,
                         help="Effort level 1-10 (default: 5)")
    forge_p.add_argument("--watch", action="store_true", dest="watch",
                         help="Stream progress (default: true)")
    forge_p.add_argument("--no-watch", action="store_false", dest="watch",
                         help="Don't stream progress")
    forge_p.set_defaults(watch=True)

    # adk mail — one-command sovereign mail setup (Proton Bridge -> MailCore)
    from adk.commands.mail import register_parser as _register_mail_parser
    _register_mail_parser(sub)

    # adk briefs — the executive-brief delivery plane (host store)
    briefs_p = sub.add_parser("briefs", help="List and read executive briefs")
    briefs_sub = briefs_p.add_subparsers(dest="briefs_command")
    briefs_sub.add_parser("list", help="List recorded briefs")
    briefs_show_p = briefs_sub.add_parser("show", help="Print one brief in full")
    briefs_show_p.add_argument("brief_id", help="The session id of the brief")

    # adk notebook — plan, run, and inspect Agent Notebooks (.anb) on Genesis
    nb_p = sub.add_parser(
        "notebook", help="Plan, run, and inspect Agent Notebooks (.anb) on Genesis")
    nb_sub = nb_p.add_subparsers(dest="nb_command")

    nb_plan_p = nb_sub.add_parser("plan", help="Create a notebook from a natural-language task")
    nb_plan_p.add_argument("prompt", nargs="+", help="The task to plan a notebook for")
    nb_plan_p.add_argument("--agent", default="atlas", help="Planning agent (default: atlas)")
    nb_plan_p.add_argument("--effort", type=int, default=5, help="Planner effort 1-10 (default: 5)")
    nb_plan_p.add_argument("--context", default="", help="Extra context to ground the plan")

    nb_list_p = nb_sub.add_parser("list", help="List Agent Notebooks")
    nb_list_p.add_argument("--workspace", default="", help="Filter by workspace")
    nb_list_p.add_argument("--status", default="", help="Filter by status (draft/ready/running/completed)")
    nb_list_p.add_argument("--limit", type=int, default=50, help="Max notebooks to return (default: 50)")
    nb_list_p.add_argument("--local", action="store_true",
                           help="Read this host's index only (works with the platform down)")

    nb_get_p = nb_sub.add_parser("get", help="Show a notebook definition (cells, spec, variables)")
    nb_get_p.add_argument("notebook_id", help="Notebook id")

    nb_run_p = nb_sub.add_parser("run", help="Execute a notebook; returns a run handle")
    nb_run_p.add_argument("notebook_id", help="Notebook id")
    nb_run_p.add_argument("--var", action="append", default=[], metavar="KEY=VALUE",
                          help="Set a run variable (repeatable)")
    nb_run_p.add_argument("--mode", default="sequential",
                          choices=["sequential", "parallel"], help="Execution mode")
    nb_run_p.add_argument("--dry-run", action="store_true",
                          help="Show what a run would execute; run nothing")
    nb_run_p.add_argument("--allow-side-effects", action="store_true",
                          help="Run although cells can change things (agent, script and "
                               "service cells); refused without it")

    nb_status_p = nb_sub.add_parser("status", help="Show a run's status, cell traces, and cost")
    nb_status_p.add_argument("run_id", help="Run id (from `notebook run`)")

    nb_export_p = nb_sub.add_parser("export", help="Export a notebook to a Jupyter .ipynb file")
    nb_export_p.add_argument("notebook_id", help="Notebook id")
    nb_export_p.add_argument("-o", "--output", default="", help="Output path (default: ./<id>.ipynb)")

    # adk solve — the reasoning loop on a named environment (adk/commands/solve.py)
    from adk.commands.solve import register_parser as _register_solve
    _register_solve(sub)

    # adk bench calibrate — empirical capability profiles & MCTS route calibration
    from adk.commands.bench_calibrate import register_parser as _register_bench
    _register_bench(sub)

    # adk modelforge / aitherbench / eject — AitherTrain, AitherBench SaaS & Sovereign Off-Ramp
    from adk.forge_bench_cli import register_forge_bench_subparsers
    register_forge_bench_subparsers(sub)

    # adk aithercore (alias: adk local) — turnkey ghcr.io/aitherium/aithercore + awsh auto-wiring
    from adk.aithercore_local import register_aithercore_subparsers
    register_aithercore_subparsers(sub)

    # adk router — zero-Docker local multi-model router (OpenAI + Anthropic API)
    try:
        from adk.commands.router import register_parser as _register_router
        _register_router(sub)
    except ImportError:
        pass

    # adk spend — cloud LLM spend + DeepSeek balance (adk/commands/spend.py)
    from adk.commands.spend import register_parser as _register_spend
    _register_spend(sub)

    # adk free-cloud — FreeLLMAPI, your own free-tier keys (adk/commands/free_cloud.py)
    from adk.commands.free_cloud import register_parser as _register_free_cloud
    _register_free_cloud(sub)

    # adk auth — External OAuth providers (e.g. Google AI Plan) (adk/commands/auth.py)
    from adk.commands.auth import register_parser as _register_auth
    _register_auth(sub)

    # adk crypto — self-service crypto payment settings (adk/commands/crypto.py)
    from adk.commands.crypto import register_parser as _register_crypto
    _register_crypto(sub)

    # adk fleet-host — the awnix fleet host (adk/commands/fleet_host.py)
    from adk.commands.fleet_host import register_parser as _register_fleet_host
    _register_fleet_host(sub)
    from adk.commands.fleet_verbs import register_gpu_parser as _register_gpu
    _register_gpu(sub)
    from adk.commands.fleet_verbs import register_inference_parser as _register_inference
    _register_inference(sub)

    # adk wm — world model management (status, inspect, train, reset)
    wm_p = sub.add_parser(
        "wm", help="World model management (status, inspect, train, reset, dream)")
    wm_sub = wm_p.add_subparsers(dest="wm_command")

    wm_sub.add_parser("status", help="List all agents with checkpoints")

    wm_inspect_p = wm_sub.add_parser("inspect", help="Show learned effects for an agent")
    wm_inspect_p.add_argument("agent", help="Agent ID (e.g., agent.aither)")

    wm_train_p = wm_sub.add_parser("train", help="Force a bootstrap/refit now")
    wm_train_p.add_argument("agent", help="Agent ID (e.g., agent.aither)")

    wm_reset_p = wm_sub.add_parser("reset", help="Delete checkpoint + transitions")
    wm_reset_p.add_argument("agent", help="Agent ID (e.g., agent.aither)")
    wm_reset_p.add_argument("--yes", action="store_true", help="Skip confirmation prompt")

    wm_dream_p = wm_sub.add_parser(
        "dream", help="What a fleet world model imagines next (cns | prospector | arc)")
    wm_dream_p.add_argument("source", nargs="?", default="cns",
                            choices=["cns", "prospector", "arc"])
    wm_dream_p.add_argument("--modality", choices=["telemetry", "steps"], default="telemetry",
                            help="cns only: which decoded modality")
    wm_dream_p.add_argument("--steps", type=int, default=6, help="imagined steps (cns, arc)")
    wm_dream_p.add_argument("--rows", type=int, default=16, help="prospector: features shown")
    wm_dream_p.add_argument("--action", type=int, default=1, help="arc: action to imagine")
    wm_dream_p.add_argument("--open", action="store_true", help="open the viewer page")
    wm_dream_p.add_argument("--json", action="store_true", help="raw JSON")

    wm_sys_p = wm_sub.add_parser(
        "system", help="The world model of AitherOS itself (CNS): status, surprise, forecast,"
                       " whatif, episodes, check, pulse")
    wm_sys_sub = wm_sys_p.add_subparsers(dest="system_command")
    wm_sys_sub.add_parser("status", help="Model, held-out eval, explorer coverage")
    wm_sys_s = wm_sys_sub.add_parser("surprise", help="Surprise now (one object or the top)")
    wm_sys_s.add_argument("object_id", nargs="?", help="e.g. svc:genesis")
    wm_sys_sub.add_parser("forecast", help="Objects glowing warn/alert")
    wm_sys_w = wm_sys_sub.add_parser("whatif", help="Learned cascade if OBJECT goes down")
    wm_sys_w.add_argument("object_id", help="e.g. svc:redis")
    wm_sys_sub.add_parser("episodes", help="Recent exploration episodes")
    wm_sys_c = wm_sys_sub.add_parser("check", help="Owner precedents a planned action matches")
    wm_sys_c.add_argument("action", help="the action, e.g. 'podman network prune'")
    wm_sys_sub.add_parser("pulse", help="The anonymous public pulse")
    wm_sys_p.add_argument("--json", action="store_true", help="raw JSON")

    # adk graph — provenance graph CLI: status, drain, claim, ground, context, leaves, runs, show, purge
    graph_p = sub.add_parser("graph", help="Provenance graph management (status, drain, claim, ground, context, leaves, lineage, runs, show, purge)")
    graph_sub = graph_p.add_subparsers(dest="graph_command")

    # adk vs — Blackbox VS social challenge links, Ed25519 trophy cards & AitherSprite sync
    try:
        from adk.commands.vs import register_vs_parser as _register_vs_parser
        _register_vs_parser(sub)
    except ImportError:
        pass

    gs_status_p = graph_sub.add_parser("status", help="Show spool stats + platform health")
    gs_status_p.add_argument("--json", action="store_true", help="JSON output for scripting")

    gs_drain_p = graph_sub.add_parser("drain", help="Force drain pending spool entries")
    gs_drain_p.add_argument("--limit", type=int, default=100, help="Max entries to drain (default: 100)")
    gs_drain_p.add_argument("--json", action="store_true", help="JSON output")

    gs_claim_p = graph_sub.add_parser("claim", help="Record a claim from the shell")
    gs_claim_p.add_argument("statement", help="Claim statement text")
    gs_claim_p.add_argument("--source", action="append", dest="source", help="Source URI (repeatable)")
    gs_claim_p.add_argument("--inference", action="store_true", help="Mark as inferred (requires --derived-from)")
    gs_claim_p.add_argument("--derived-from", action="append", dest="derived_from", help="Source node id (repeatable, required if --inference)")
    gs_claim_p.add_argument("--json", action="store_true", help="JSON output")

    gs_ground_p = graph_sub.add_parser("ground", help="Check platform grounding of a statement")
    gs_ground_p.add_argument("statement", help="Statement to ground")
    gs_ground_p.add_argument("--json", action="store_true", help="JSON output")

    gs_context_p = graph_sub.add_parser("context", help="Fetch bounded context subgraph for a task")
    gs_context_p.add_argument("task", help="Task description")
    gs_context_p.add_argument("--hops", type=int, default=2, help="Graph traversal depth (default: 2)")
    gs_context_p.add_argument("--budget", type=int, default=4000, help="Max tokens in response (default: 4000)")
    gs_context_p.add_argument("--json", action="store_true", help="JSON output")

    gs_leaves_p = graph_sub.add_parser("leaves", help="Fetch leaf/frontier nodes (unexplored)")
    gs_leaves_p.add_argument("--limit", type=int, default=50, help="Max leaves (default: 50)")
    gs_leaves_p.add_argument("--json", action="store_true", help="JSON output")

    gs_lineage_p = graph_sub.add_parser("lineage", help="Show ancestry path for a node")
    gs_lineage_p.add_argument("node_id", help="Node ID")
    gs_lineage_p.add_argument("--json", action="store_true", help="JSON output")

    gs_runs_p = graph_sub.add_parser("runs", help="List recent runs from local spool")
    gs_runs_p.add_argument("--limit", type=int, default=50, help="Max runs (default: 50)")
    gs_runs_p.add_argument("--json", action="store_true", help="JSON output")

    gs_show_p = graph_sub.add_parser("show", help="Show one node with its edges")
    gs_show_p.add_argument("node_id", help="Node ID")
    gs_show_p.add_argument("--json", action="store_true", help="JSON output")

    gs_purge_p = graph_sub.add_parser("purge", help="Purge old sent entries from spool")
    gs_purge_p.add_argument("--older-than", type=int, default=7, help="Days old (default: 7)")
    gs_purge_p.add_argument("--json", action="store_true", help="JSON output")

    # adk baseline -- the ready-to-code component table. A NEW verb, deliberately
    # not `adk doctor`: doctor is generated by gen_aw_doctor.py and a hand-edit
    # there is reverted on the next regeneration.
    baseline_p = sub.add_parser(
        "baseline",
        help="Report the ready-to-code component baseline (--json, --sync)")
    baseline_p.add_argument("--json", action="store_true", help="Emit rows as JSON")
    baseline_p.add_argument(
        "--sync", action="store_true",
        help="Compare installed components with ~/.aither/baseline.json "
             "(0 match, 1 drift, 2 no record)")

    tui_p = sub.add_parser(
        "tui",
        help="Launch the Aither interactive TUI (awsh-tui), installing via uv on first run")
    tui_p.add_argument(
        "--lite", action="store_true",
        help="Launch minimal Node aither-shell instead of the full TUI")
    tui_p.add_argument(
        "tui_args", nargs=argparse.REMAINDER,
        help="Extra arguments forwarded directly to awsh-tui")


# ── Forge subcommand handler ─────────────────────────────────────────────


AWSH_TUI_RELEASES_API = "https://api.github.com/repos/Aitherium/awsh-tui/releases/latest"
AWSH_TUI_WHEEL_FALLBACK_URL = (
    "https://github.com/Aitherium/awsh-tui/releases/download/v3.0.0/"
    "awsh_tui-3.0.0-py3-none-any.whl"
)


def _resolve_awsh_tui_wheel_url(timeout: float = 5.0) -> str:
    """Resolve the latest awsh-tui wheel URL from GitHub Releases with offline fallback."""
    override = os.environ.get("AITHER_TUI_WHEEL_URL", "").strip()
    if override:
        return override

    import json as _json
    import urllib.request

    try:
        req = urllib.request.Request(
            AWSH_TUI_RELEASES_API,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "awdk-tui",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return AWSH_TUI_WHEEL_FALLBACK_URL
            data = _json.loads(resp.read().decode("utf-8"))
        assets = data.get("assets") if isinstance(data, dict) else None
        if isinstance(assets, list):
            for prefix in ("awsh_tui-", ""):
                for asset in assets:
                    if not isinstance(asset, dict):
                        continue
                    name = str(asset.get("name") or "")
                    url = str(asset.get("browser_download_url") or "")
                    if name.startswith(prefix) and name.endswith(".whl") and url.startswith("https://"):
                        return url
    except Exception:
        pass
    return AWSH_TUI_WHEEL_FALLBACK_URL


def cmd_tui(args) -> int:
    """Launch Aither TUI (awsh-tui), auto-bootstrapping via uv if needed."""
    import shutil
    import subprocess
    from pathlib import Path

    extra = list(getattr(args, "tui_args", None) or [])
    if extra and extra[0] == "--":
        extra = extra[1:]

    if getattr(args, "lite", False):
        lite_bin = shutil.which("aither-shell") or shutil.which("awsh")
        if lite_bin:
            return subprocess.call([lite_bin, "--lite", *extra])
        print("aither-shell not found on PATH. Install via: npm i -g @aitherium/awsh", file=sys.stderr)
        return 1

    home = Path.home()
    candidates = [
        os.environ.get("AITHER_TUI_BIN", "").strip(),
        str(home / ".local" / "bin" / ("aither-tui.exe" if os.name == "nt" else "aither-tui")),
        str(home / ".local" / "share" / "awsh-tui" / ".venv" / ("Scripts/aither-tui.exe" if os.name == "nt" else "bin/aither-tui")),
        shutil.which("aither-tui") or "",
    ]
    tui_bin = next((c for c in candidates if c and Path(c).is_file()), "")

    if not tui_bin:
        uv = shutil.which("uv")
        if uv:
            print("[adk tui] Installing awsh-tui via uv...", file=sys.stderr)
            rc = subprocess.call([uv, "tool", "install", "awsh-tui"])
            if rc != 0:
                wheel_url = _resolve_awsh_tui_wheel_url()
                rc = subprocess.call([uv, "tool", "install", "--from", wheel_url, "awsh-tui"])
            if rc == 0:
                tui_bin = shutil.which("aither-tui") or str(
                    home / ".local" / "bin" / ("aither-tui.exe" if os.name == "nt" else "aither-tui")
                )

    if tui_bin and Path(tui_bin).is_file():
        return subprocess.call([tui_bin, *extra])

    print("Aither TUI not installed. Run: uv tool install awsh-tui  (or npm i -g @aitherium/awsh)", file=sys.stderr)
    return 1


def _fusion_api_request(
    args: Any,
    method: str,
    path: str,
    body: Optional[dict[str, Any]] = None,
    timeout: float = 15.0,
) -> tuple[int, Any, str]:
    """Call ``/v1/fusion/*`` on Aither Router (:8150) with automatic fallback to awsh (:8362)."""
    import httpx
    from adk._router_probe import alternate_router_scheme_url, should_retry_alternate_scheme
    from adk.harnesses.daemon import (
        DEFAULT_HOST,
        _fusion_router_url,
        _loopback_tls_verify,
        _normalize_router_root_url,
        resolve_token,
        resolve_windows_bind_port,
    )

    router_base = _normalize_router_root_url(getattr(args, "router_url", "") or "") or _fusion_router_url()
    harness_base = (
        (getattr(args, "harness_url", "") or "").strip().rstrip("/")
        or os.environ.get("AITHER_HARNESS_URL", "").strip().rstrip("/")
    )
    if not harness_base:
        hport, _ = resolve_windows_bind_port(0)
        harness_base = f"http://{DEFAULT_HOST}:{hport}"

    common_headers: dict[str, str] = {}
    tid = (getattr(args, "tenant_id", "") or "").strip()
    wid = (getattr(args, "workspace_id", "") or "").strip()
    if tid:
        common_headers["X-Aither-Tenant"] = tid
    if wid:
        common_headers["X-Aither-Workspace"] = wid

    candidates: list[tuple[str, dict[str, str], bool]] = [(router_base, dict(common_headers), True)]
    alt_router = alternate_router_scheme_url(router_base)
    if alt_router and alt_router != router_base:
        candidates.append((alt_router, dict(common_headers), False))
    if harness_base != router_base:
        h_headers = dict(common_headers)
        try:
            tok = resolve_token("")
            if tok:
                h_headers["Authorization"] = f"Bearer {tok}"
        except Exception:  # noqa: BLE001
            pass
        candidates.append((harness_base, h_headers, False))

    last_err = ""
    last_url = router_base + path
    skip_alt_router = False
    for base, hdrs, is_primary_router in candidates:
        if skip_alt_router and base == alt_router:
            continue
        url = f"{base}{path}"
        last_url = url
        verify = _loopback_tls_verify(url)
        try:
            with httpx.Client(verify=verify, timeout=timeout, trust_env=False) as client:
                resp = client.request(method, url, json=body, headers=hdrs)
            try:
                payload = resp.json()
            except ValueError:
                payload = {"raw": resp.text[:2000]}
            return resp.status_code, payload, base
        except httpx.RequestError as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if is_primary_router and alt_router and not should_retry_alternate_scheme(url, exc):
                skip_alt_router = True
            continue
    return 0, {"ok": False, "error": f"Fusion router and harness fallback unreachable ({last_err})"}, last_url


def cmd_fusion(args: Any) -> int:
    """Handle ``adk fusion <presets|policy|usage|run>``."""
    subcmd = getattr(args, "fusion_command", None)
    as_json = bool(getattr(args, "json", False))
    if not subcmd:
        print(
            "Usage:\n"
            "  adk fusion presets [--json]\n"
            "  adk fusion policy [--preset sovereign|balanced|max] [--json]\n"
            "  adk fusion usage [--json]\n"
            '  adk fusion run "<task>" [--preset sovereign|balanced|max] [--mode code_edit|qa] [--cwd .] [--json]'
        )
        return 0

    if subcmd == "presets":
        status, data, via = _fusion_api_request(args, "GET", "/v1/fusion/presets", timeout=10.0)
        if status == 0 or status >= 400:
            if as_json:
                print(json.dumps({"ok": False, "status": status, "via": via, "error": data}, indent=2))
            else:
                print(f"Error ({status}) via {via}: {data}", file=sys.stderr)
            return 2 if status == 0 else 1
        if as_json:
            print(json.dumps(data, indent=2))
            return 0
        raw_presets = data.get("presets") if isinstance(data, dict) else []
        if isinstance(raw_presets, dict):
            presets = [
                {"id": k, **(v if isinstance(v, dict) else {"label": str(v)})}
                for k, v in raw_presets.items()
            ]
        elif isinstance(raw_presets, list):
            presets = [p for p in raw_presets if isinstance(p, dict)]
        else:
            presets = []
        print(f"AitherOS Fusion Presets (via {via}):")
        for p in presets:
            pid = str(p.get("id") or p.get("name") or "?")
            label = str(p.get("label") or "")
            cost = p.get("est_cost_per_task_usd")
            cost_s = f"${float(cost):.2f}/task" if cost is not None else "-"
            print(f"  {pid:12s} {cost_s:12s} {label}")
            if p.get("description"):
                print(f"               {str(p['description'])[:120]}")
        return 0

    if subcmd == "policy":
        updates: dict[str, Any] = {}
        preset = (getattr(args, "preset", "") or "").strip().lower()
        if preset:
            updates["preset"] = preset
        if getattr(args, "allow_cloud_egress", None) is not None:
            updates["allow_cloud_egress"] = bool(args.allow_cloud_egress)
        if getattr(args, "max_task_usd", None) is not None:
            updates["max_task_usd"] = float(args.max_task_usd)
        if getattr(args, "daily_cap_usd", None) is not None:
            updates["daily_cap_usd"] = float(args.daily_cap_usd)

        if updates:
            status, data, via = _fusion_api_request(args, "PUT", "/v1/fusion/policy", body=updates, timeout=15.0)
        else:
            status, data, via = _fusion_api_request(args, "GET", "/v1/fusion/policy", timeout=10.0)
        if status == 0 or status >= 400:
            if as_json:
                print(json.dumps({"ok": False, "status": status, "via": via, "error": data}, indent=2))
            else:
                print(f"Error ({status}) via {via}: {data}", file=sys.stderr)
            return 2 if status == 0 else 1
        if as_json:
            print(json.dumps(data, indent=2))
            return 0
        pol = (data.get("policy") if isinstance(data, dict) else None) or data
        bm = data.get("billing_mode") if isinstance(data, dict) else None
        action_label = "updated" if updates else "active"
        print(f"AitherOS Fusion Policy ({action_label}, via {via}):")
        print(f"  preset           : {pol.get('preset')}")
        print(f"  billing_mode     : {bm or pol.get('billing_mode')}")
        print(f"  cloud_egress     : {pol.get('allow_cloud_egress')}")
        print(f"  max_task_usd     : {pol.get('max_task_usd')}")
        print(f"  daily_cap_usd    : {pol.get('daily_cap_usd')}")
        print(f"  tier0_fast       : {pol.get('tier0_fast_model')}")
        print(f"  tier0_architect  : {pol.get('tier0_architect_model')}")
        print(f"  tier1_builder    : {pol.get('tier1_builder_model')}")
        print(f"  tier2_closer     : {pol.get('tier2_closer_model')} ({pol.get('tier2_provider')})")
        return 0

    if subcmd == "usage":
        status, data, via = _fusion_api_request(args, "GET", "/v1/fusion/usage", timeout=10.0)
        if status == 0 or status >= 400:
            if as_json:
                print(json.dumps({"ok": False, "status": status, "via": via, "error": data}, indent=2))
            else:
                print(f"Error ({status}) via {via}: {data}", file=sys.stderr)
            return 2 if status == 0 else 1
        if as_json:
            print(json.dumps(data, indent=2))
            return 0
        print(f"AitherOS Fusion Usage (via {via}):")
        if isinstance(data, dict):
            for k in ("tenant_id", "workspace_id", "billing_mode", "runs_today", "total_runs",
                      "spend_today_usd", "daily_cap_usd", "daily_remaining_usd",
                      "tier0_tokens", "tier1_tokens", "tier2_tokens"):
                if k in data:
                    print(f"  {k:20s}: {data[k]}")
        return 0

    if subcmd == "run":
        task = (getattr(args, "task", "") or "").strip()
        if not task:
            print("Error: task is required", file=sys.stderr)
            return 2
        cwd = os.path.abspath(getattr(args, "cwd", ".") or ".")
        budget_s = float(getattr(args, "budget_seconds", 600.0) or 600.0)
        payload: dict[str, Any] = {
            "task": task,
            "mode": getattr(args, "mode", "code_edit") or "code_edit",
            "workspace_dir": cwd,
            "budget_seconds": budget_s,
            "surface": "adk-cli",
        }
        preset = (getattr(args, "preset", "") or "").strip().lower()
        if preset:
            payload["preset"] = preset
        run_timeout = max(120.0, min(budget_s + 60.0, 1200.0))
        status, data, via = _fusion_api_request(args, "POST", "/v1/fusion/run", body=payload, timeout=run_timeout)
        if status == 0 or status >= 400:
            if as_json:
                print(json.dumps({"ok": False, "status": status, "via": via, "error": data}, indent=2))
            else:
                print(f"Error ({status}) via {via}: {data}", file=sys.stderr)
            return 2 if status == 0 else 1
        if as_json:
            print(json.dumps(data, indent=2, default=str))
            return 0 if (isinstance(data, dict) and data.get("ok", True)) else 1
        passed = data.get("ignis_passed", data.get("ok")) if isinstance(data, dict) else False
        print(f"Fusion run ({'PASS' if passed else 'INCOMPLETE'}, via {via}):")
        if isinstance(data, dict):
            for k in ("preset", "mode", "cost_usd", "wall_seconds", "rounds", "writes", "ignis_passed"):
                if k in data:
                    print(f"  {k:14s}: {data[k]}")
            reply = str(data.get("final_reply") or data.get("answer") or "").strip()
            if reply:
                print("\n" + reply[:2000])
        return 0 if passed else 1

    print(f"Unknown fusion subcommand: {subcmd}", file=sys.stderr)
    return 2


def cmd_forge(args) -> int:
    """Dispatch a task to Genesis /forge/dispatch with optional streaming."""
    import httpx

    task = getattr(args, "task", "")
    agent = getattr(args, "agent", "demiurge")
    effort = getattr(args, "effort", 5)
    watch = getattr(args, "watch", True)

    if not task:
        print("Error: task is required", file=sys.stderr)
        return 1

    genesis_url = _get_genesis_url()

    # Build request payload
    payload = {
        "task": task,
        "agent": agent,
        "effort": effort,
    }

    try:
        # Dispatch to Genesis
        with httpx.Client(verify=tls_verify()) as client:
            try:
                response = client.post(
                    f"{genesis_url}/forge/dispatch",
                    json=payload,
                    timeout=30.0,
                )
            except Exception as e:
                print(
                    f"Error: Genesis offline or unreachable ({genesis_url})",
                    file=sys.stderr,
                )
                print(f"  {type(e).__name__}: {e}", file=sys.stderr)
                return 1

            if response.status_code != 200:
                try:
                    err_data = response.json()
                    print(
                        f"Error: Genesis returned {response.status_code}",
                        file=sys.stderr,
                    )
                    print(f"  {err_data.get('detail', 'Unknown error')}",
                          file=sys.stderr)
                except Exception:
                    print(
                        f"Error: Genesis returned {response.status_code}: "
                        f"{response.text[:200]}",
                        file=sys.stderr,
                    )
                return 1

            dispatch_result = response.json()
            session_id = dispatch_result.get("session_id", "unknown")
            print(f"Session ID: {session_id}")

        # Stream if requested
        if watch:
            return _stream_forge_session(genesis_url, session_id)

        return 0

    except Exception as e:
        print(f"Error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


def cmd_notebook(args) -> int:
    """Plan, run, and inspect Agent Notebooks via the ADK notebook tools."""
    from adk import notebook_tools as nt

    sub = getattr(args, "nb_command", None)
    if not sub:
        print("Usage: adk notebook <plan|list|get|run|status|export> ...", file=sys.stderr)
        return 1

    if sub == "plan":
        prompt = " ".join(getattr(args, "prompt", []) or [])
        out = nt.notebook_plan(prompt, agent=args.agent, effort=args.effort,
                               context=args.context)
    elif sub == "list":
        if getattr(args, "local", False):
            from adk.commands.briefs import notebooks_from_index, print_notebooks, read_index
            index, why = read_index()
            if why:
                # Could not look: say so and exit 2, never an empty list and 0.
                print("  " + why, file=sys.stderr)
                return 2
            print_notebooks(notebooks_from_index(index))
            return 0
        out = nt.notebook_list(workspace=args.workspace, status=args.status,
                               limit=args.limit)
    elif sub == "get":
        out = nt.notebook_get(args.notebook_id)
    elif sub == "run":
        variables: dict = {}
        for pair in getattr(args, "var", []) or []:
            if "=" in pair:
                k, v = pair.split("=", 1)
                variables[k.strip()] = v
            else:
                print(f"Warning: ignoring malformed --var '{pair}' (expected KEY=VALUE)",
                      file=sys.stderr)
        out = nt.notebook_execute(args.notebook_id, variables=variables or None,
                                  mode=args.mode,
                                  allow_side_effects=getattr(args, "allow_side_effects", False),
                                  dry_run=getattr(args, "dry_run", False))
    elif sub == "status":
        out = nt.notebook_run_status(args.run_id)
    elif sub == "export":
        out = nt.notebook_export(args.notebook_id, path=args.output)
    else:
        print(f"Unknown notebook subcommand: {sub}", file=sys.stderr)
        return 1

    # Tools return JSON strings; pretty-print and set exit code on error.
    try:
        parsed = json.loads(out)
    except Exception:
        print(out)
        return 0
    if isinstance(parsed, dict) and parsed.get("error"):
        print(json.dumps(parsed, indent=2, default=str))
        if sub == "list":
            # The platform cannot answer, but this host still knows every
            # notebook IT created. Show them and say which one failed, rather
            # than letting an unreachable platform read as an empty list.
            from adk.commands.briefs import notebooks_from_index, print_notebooks
            rows = notebooks_from_index()
            if rows:
                print("\n  Platform unreachable — showing this host's index instead:")
                print_notebooks(rows)
                return 2
        return 1
    print(json.dumps(parsed, indent=2, default=str))
    return 0


def _stream_forge_session(genesis_url: str, session_id: str) -> int:
    """Stream forge session progress via GET /forge/sessions/{id}/stream (SSE)."""
    import httpx

    try:
        with httpx.Client(verify=tls_verify()) as client:
            stream_url = f"{genesis_url}/forge/sessions/{session_id}/stream"
            try:
                with client.stream(
                    "GET",
                    stream_url,
                    timeout=300.0,  # 5 minutes for long-running tasks
                ) as response:
                    if response.status_code != 200:
                        print(
                            f"Error: Stream returned {response.status_code}",
                            file=sys.stderr,
                        )
                        return 1

                    # Parse SSE lines
                    for line in response.iter_lines():
                        if not line:
                            continue
                        line = line.strip()
                        if line.startswith("data: "):
                            data_str = line[6:]  # Remove "data: " prefix
                            try:
                                data = json.loads(data_str)
                                phase = data.get("phase", "")
                                message = data.get("message", "")

                                if phase:
                                    print(f"[{phase}] {message}")
                                else:
                                    print(message)

                                # Check for final result or error
                                if data.get("status") == "completed":
                                    result = data.get("result", "")
                                    if result:
                                        print(f"\nResult:\n{result}")
                                    pr_url = data.get("pr_url", "")
                                    if pr_url:
                                        print(f"PR: {pr_url}")
                                    return 0
                                elif data.get("status") == "failed":
                                    error = data.get("error", "Unknown error")
                                    print(
                                        f"Error: {error}",
                                        file=sys.stderr,
                                    )
                                    return 1

                            except json.JSONDecodeError:
                                # Not JSON, print as-is
                                print(line)

                    # Stream ended without explicit completion
                    print("Stream ended", file=sys.stderr)
                    return 0

            except httpx.ReadTimeout:
                print(
                    "Error: Stream timeout (task taking longer than 5 min)",
                    file=sys.stderr,
                )
                return 1
            except Exception as e:
                print(f"Error streaming: {type(e).__name__}: {e}",
                      file=sys.stderr)
                return 1

    except Exception as e:
        print(f"Error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


# ── MCP subcommand handlers ───────────────────────────────────────────────


def _cmd_acp_serve(args) -> int:
    """Serve an AitherOS agent over ACP stdio — the editor-facing entrypoint.

    An ACP client (JetBrains, Zed, VS Code, neovim, the ACP registry) runs
    ``adk acp serve`` as a subprocess and drives it over stdio JSON-RPC. The
    served agent is a real :class:`AitherAgent` on the configured LLM backend;
    its approval gate maps onto ACP ``session/request_permission``.
    """
    import asyncio

    from adk.acp_server import serve_stdio
    from adk.agent import AitherAgent
    from adk.llm import LLMRouter

    async def _run() -> None:
        llm = LLMRouter(model=args.model) if args.model else LLMRouter()
        # Backend resolution is DEFERRED to the first prompt, on purpose.
        #
        # This used to `await llm.get_provider()` here so a missing backend
        # failed loudly at startup. That is the wrong place: `initialize` and
        # `authenticate` need no model, and an ACP client — including the ACP
        # registry's CI verifier, which handshakes on a machine with no fleet,
        # no local model server and no API key — sees the process exit before it can read
        # the `authMethods` it is there to check. The failure surfaces as
        # "timeout waiting for initialize", i.e. as a protocol bug.
        #
        # Loudness is preserved where it belongs: the first `session/prompt`
        # resolves the provider and its failure becomes a real turn error.
        agent = AitherAgent(
            name=args.name,
            llm=llm,
            system_prompt=(
                "You are an AitherOS agent exposed over the Agent Client Protocol. "
                "Complete the user's request directly, using your tools when helpful."
            ),
        )
        await serve_stdio(agent, name=args.name, version=args.version)

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass
    return 0


def _cmd_acp_login(args) -> int:
    """ACP **Terminal Auth** entrypoint — interactive AitherIdentity sign-in.

    An ACP client that picks the `aither-terminal` auth method re-launches this
    process with the method's `args` (`["acp", "login"]`) in a real terminal, so
    everything here must be visible on a TTY and must exit non-zero on failure —
    a login that prints nothing and exits 0 tells the editor the user is signed
    in when they are not.
    """
    import asyncio

    from adk.auth import AuthError, begin_device_login, finish_device_login

    async def _run() -> int:
        try:
            challenge = await begin_device_login()
        except AuthError as e:
            print(f"Could not start sign-in: {e}")
            return 1
        except Exception as e:  # noqa: BLE001 — network/DNS/proxy land here
            # `{e}` alone printed "Could not reach AitherIdentity:" with NOTHING
            # after it, because several httpx errors carry an empty str(). A
            # failure message that names no cause is barely better than silence.
            print(f"Could not reach AitherIdentity: {type(e).__name__}: {e}".rstrip(": "))
            return 1

        print()
        print("  Sign in to Aitherium")
        print(f"    1. open  {challenge.verification_uri}")
        print(f"    2. enter {challenge.user_code}")
        print()
        try:
            import webbrowser

            webbrowser.open(challenge.verification_uri_complete)
        except Exception as e:  # noqa: BLE001 — headless box has no browser
            # Not fatal: the URL and code are printed above and are enough. Say
            # so rather than swallowing it, or a user on a box where the browser
            # never opens has no way to tell that was expected.
            print(f"  (could not open a browser here: {e} — use the link above)")

        print("  Waiting for approval...")
        try:
            creds = await finish_device_login(challenge)
        except AuthError as e:
            print(f"  Sign-in failed: {e}")
            return 1
        who = (creds.user or {}).get("email") or (creds.user or {}).get("username") or ""
        print(f"  Signed in{f' as {who}' if who else ''}.")
        return 0

    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:
        print("\n  Sign-in cancelled.")
        return 1


def _cmd_acp_connect(args) -> int:
    """Connect to an external ACP agent and report its identity and capabilities."""
    import asyncio
    import os

    from adk.acp import ACPClient

    async def _run() -> int:
        client = ACPClient(command=args.agent_command, args=args.arg)
        await client.connect()
        try:
            caps = await client.initialize()
            print(f"Connected to ACP agent: {caps.agent_name} v{caps.agent_version}")
            print(f"  protocol: {caps.protocol_version}")
            sid = await client.create_session(cwd=os.getcwd())
            print(f"  session:  {sid}")
        finally:
            await client.disconnect()
        return 0

    return asyncio.run(_run())


def _cmd_acp_prompt(args) -> int:
    """Prompt an external ACP agent once and print its reply."""
    import asyncio
    import os

    from adk.acp import ACPClient

    async def _run() -> int:
        client = ACPClient(command=args.agent_command, args=args.arg)
        await client.connect()
        try:
            await client.initialize()
            sid = await client.create_session(cwd=os.getcwd())
            result = await client.prompt(sid, args.message, drain_timeout=args.timeout)
            print(result.text)
        finally:
            await client.disconnect()
        return 0

    return asyncio.run(_run())


def _cmd_acp_list_sessions(args) -> int:
    """List the sessions an external ACP agent currently holds."""
    import asyncio

    from adk.acp import ACPClient

    async def _run() -> int:
        client = ACPClient(command=args.agent_command, args=args.arg)
        await client.connect()
        try:
            await client.initialize()
            sessions = await client.list_sessions()
            for s in sessions:
                print(s)
        finally:
            await client.disconnect()
        return 0

    return asyncio.run(_run())


def _cmd_acp_config(args) -> int:
    """Emit editor config that runs ``adk acp serve`` as an ACP agent.

    Every ACP editor needs (a) a way to launch the agent on stdio and (b) the
    agent's advertised identity. The zed/registry format is the canonical
    ``agent.json``; the others embed the same launch command in their own
    shape. ``--command`` overrides the embedded serve command.
    """
    import json

    if args.agent_command:
        serve_argv = args.agent_command.split()
    else:
        serve_argv = [sys.executable, "-m", "adk.cli", "acp", "serve"]
    agent_json = {
        "name": "awdk",
        "description": "AitherOS agent exposed over the Agent Client Protocol",
        "distribution": {"type": "pip", "package": "awdk"},
        "runtime": {"type": "stdio", "command": serve_argv},
        "capabilities": {
            "session": {"list": {}, "resume": {}, "close": {}, "delete": {}},
            "prompt": {"text": {}},
        },
    }

    if args.ide == "zed":
        # Zed's ACP integration reads .zed/agents/<name>/agent.json (the ACP
        # registry agent schema).
        print(json.dumps(agent_json, indent=2))
        print(
            "\n# Install: save as .zed/agents/awdk/agent.json and restart Zed."
        )
    elif args.ide == "jetbrains":
        # JetBrains' ACP plugin reads the same agent.json via its registry path.
        print(json.dumps(agent_json, indent=2))
        print("\n# Install: register this agent.json with the JetBrains ACP plugin.")
    elif args.ide == "vscode":
        print(json.dumps(agent_json, indent=2))
        print(
            "\n# Install: point the VS Code ACP extension at this agent.json "
            "(or its folder) as a custom agent."
        )
    else:  # neovim
        print(json.dumps(agent_json, indent=2))
        print(
            "\n# Install: configure your neovim ACP client to spawn the command "
            "in this agent.json's runtime.command."
        )
    return 0


def _cmd_mcp_setup(args) -> int:
    """Generate IDE MCP config with OAuth-first auth.

    ``--bake-token`` bakes only a credential the gateway has just accepted on a
    real authenticated ``tools/list``. If the gateway answers and refuses every
    credential on this machine, nothing is written and the exit code is 1.
    """
    from adk.mcp_setup import (
        generate_config,
        probe_gateway,
        resolve_gateway_url,
        select_working_auth,
        write_config,
    )

    mode = getattr(args, "mode", "local")
    ide = getattr(args, "ide", "claude-code")
    project_dir = getattr(args, "project_dir", ".")
    bake_token = getattr(args, "bake_token", False)

    url = resolve_gateway_url(mode)
    picked = None

    if bake_token:
        picked = select_working_auth(url)
        if picked["verdict"] == "none":
            print("  Auth: no token found for --bake-token")
            print("  Run 'adk login' first, then re-run this command.")
            return 1
        if picked["verdict"] == "rejected":
            print(f"  Auth: FAILED - the gateway at {url} rejected every credential on this machine:")
            for source, why in picked["tried"]:
                print(f"    - {source}: {why}")
            print("  Fix: run 'adk login' (it writes the session the gateway accepts to")
            print("       ~/.aither/session-bearer), then re-run this command.")
            print("  No config was written.")
            return 1
        if picked["verdict"] == "ok":
            print(f"  Auth: baking token from {picked['source']} "
                  f"(verified: tools/list returned {picked['tool_count']} tools)")
        else:  # unverified: the gateway could not be asked
            why = picked["tried"][0][1] if picked["tried"] else "gateway unreachable"
            print(f"  Auth: baking token from {picked['source']}")
            print(f"  Auth: NOT VERIFIED ({why}). Run 'adk mcp status' once the gateway is up.")
        config = generate_config(ide, url, token=picked["token"])
    else:
        print("  Auth: OAuth (IDE will handle via /authenticate)")
        config = generate_config(ide, url, token=None)

    out_path = write_config(config, ide, project_dir)
    print(f"  Config: {out_path}")
    print(f"  Gateway: {url}")

    if mode == "local":
        status = probe_gateway(url)
        if not status["connected"]:
            print("  Status: not reachable")
            print("  Tip: Run 'adk mcp node' for a lightweight local server.")
        elif picked and picked["verdict"] == "ok":
            print(f"  Status: connected, authenticated ({picked['tool_count']} tools)")
        elif picked:
            print("  Status: reachable, authentication NOT verified")
        else:
            print("  Status: reachable (health only; sign-in happens in the IDE, "
                  "so tool access is not verified here)")

        from adk.mcp_setup import ensure_local_ca_trust
        ca_result = ensure_local_ca_trust()
        if ca_result == "set":
            print("  TLS: AitherNet CA trusted")
        elif ca_result == "already":
            print("  TLS: AitherNet CA already trusted")
        elif ca_result:
            print(f"  TLS: {ca_result}")

    print()
    if not bake_token:
        print("  Restart your IDE, then use /authenticate to connect.")
    else:
        print("  Restart your IDE to apply.")
    return 0


def _cmd_mcp_node(args) -> int:
    """Start lightweight local MCP server."""
    from adk.node.server import run_node
    mode = getattr(args, "mode", "proxy")
    port = getattr(args, "port", 8182)
    run_node(mode=mode, port=port)
    return 0


def _cmd_mcp_status(args) -> int:
    """Check MCP gateway connectivity AND that a stored credential can list tools.

    ``[OK]`` means an authenticated ``tools/list`` succeeded, not that ``/health``
    answered. Exit 0 when at least one gateway is usable, else 1.
    """
    from adk.mcp_setup import _GATEWAY_URLS, auth_candidates, probe_gateway, select_working_auth

    candidates = auth_candidates()
    usable = 0
    for mode_name, url in _GATEWAY_URLS.items():
        health = probe_gateway(url)
        if not health["connected"]:
            print(f"  [--] {mode_name:8s} {url}")
            if health.get("error"):
                print(f"           {health['error']}")
            continue
        picked = select_working_auth(url, candidates)
        if picked["verdict"] == "ok":
            usable += 1
            print(f"  [OK] {mode_name:8s} {url}")
            print(f"           auth: accepted ({picked['source']}), tools={picked['tool_count']}")
            result = probe_gateway(url, picked["token"])
            if result.get("tier"):
                print(f"           tier={result['tier']}  balance={result['balance']}")
            if result.get("user"):
                print(f"           user={result['user']}")
        elif picked["verdict"] == "none":
            print(f"  [!!] {mode_name:8s} {url}")
            print("           reachable, but there is no credential on this machine: run 'adk login'")
        elif picked["verdict"] == "rejected":
            print(f"  [!!] {mode_name:8s} {url}")
            print("           reachable, but AUTH REJECTED for every stored credential:")
            for source, why in picked["tried"]:
                print(f"             - {source}: {why}")
            print("           fix: run 'adk login', then 'adk mcp setup --bake-token'")
        else:
            why = picked["tried"][0][1] if picked["tried"] else "no answer"
            print(f"  [??] {mode_name:8s} {url}")
            print(f"           reachable, but authentication could not be verified ({why})")
    return 0 if usable else 1


def _fleet_summary(doc: dict) -> str:
    """One line from a fleet verdict: state, counts, GPU, HOLD, which lane answered."""
    fl = doc.get("fleet") or {}
    running, masked, units = fl.get("running"), fl.get("masked"), fl.get("units")
    if doc.get("cannotJudge"):
        state = "CANNOT JUDGE"
    elif running == 0 and (masked or 0) > 0:
        state = "DOWN"
    elif doc.get("held"):
        state = "GPU QUIET"
    elif (masked or 0) > 0:
        state = "MIXED"
    elif (running or 0) > 0:
        state = "UP"
    else:
        state = "UNKNOWN"
    v = doc.get("vram") or {}
    gpu = (f"GPU {v['used_mib'] / 1024:.1f}/{v['total_mib'] / 1024:.0f} GiB"
           if v.get("total_mib") else "GPU ?")
    # Who holds the VRAM and which control-plane doors answer -- the desk bridge
    # attaches both from the Windows host; a distro-side fallback has neither.
    holders = [h for h in (doc.get("gpu_holders") or []) if isinstance(h, dict)][:2]
    if holders:
        gpu += " (" + ", ".join(
            f"{('ComfyUI' if 'ComfyUI' in str(h.get('hint', '')) else h.get('name', '?'))} "
            f"{float(h.get('gib') or 0):.1f}" for h in holders) + ")"
    surfaces = [s for s in (doc.get("surfaces") or []) if isinstance(s, dict)]
    doors = ""
    if surfaces:
        down = [str(s.get("id")) for s in surfaces if not s.get("up")]
        doors = (f", doors {len(surfaces) - len(down)}/{len(surfaces)} up"
                 + (f" (down: {', '.join(down)})" if down else ""))
    return (f"{state} -- {running if running is not None else '?'} container(s) running, "
            f"{masked if masked is not None else '?'}/{units if units is not None else '?'} units "
            f"masked, {gpu}, HOLD {'yes' if doc.get('held') else 'no'}{doors} "
            f"(via {doc.get('source', '?')})")


def _cmd_desk_fleet(args) -> int:
    """`adk desk fleet <verb>` -- the machine fleet through the desk bridge (fallback:
    the distro script named by AWDESK_FLEET_FALLBACK). Same verdicts as the Fleet window."""
    import json as _json

    from adk.desk_bridge import DeskBridgeClient

    verb = args.verb
    if verb in ("down", "gaming") and not getattr(args, "yes", False):
        what = "the WHOLE fleet" if verb == "down" else "the GPU models and routine runners"
        try:
            ans = input(f"Take {what} down and hold it? [y/N] ").strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            print("aborted")
            return 1
    exit_code, result = DeskBridgeClient().call_fleet(verb)
    if getattr(args, "json_output", False):
        print(_json.dumps(result, indent=2))
        return exit_code
    if verb == "panel":
        print("Fleet window opened" if exit_code == 0 else f"could not open: {result.get('error')}")
        return exit_code
    if verb == "status" or exit_code == 0:
        print(_fleet_summary(result))
        for f in result.get("failed") or []:
            print(f"  FAILED {f.get('name') or f.get('unit')}: {f.get('error') or f.get('reason')}")
    elif exit_code == 1:
        print(f"fleet {verb} refused: {result.get('error', 'refused')}")
    else:
        print(f"fleet {verb}: CANNOT JUDGE -- {result.get('error', 'no verdict')}")
    return exit_code


def _cmd_desk_commands(args) -> int:
    """`adk desk commands [filter]` -- the desk's palette rows, capped at 40 with a count."""
    import json as _json

    from adk.desk_bridge import DeskBridgeClient

    exit_code, rows = DeskBridgeClient().list_commands()
    needle = (getattr(args, "filter", "") or "").lower()
    if needle:
        rows = [r for r in rows if needle in f"{r.get('id', '')} {r.get('label', '')}".lower()]
    if getattr(args, "json_output", False):
        print(_json.dumps({"ok": exit_code == 0, "commands": rows}, indent=2))
        return exit_code
    if exit_code != 0:
        print("0 desk commands -- the desk bridge is not running (start awdesk)")
        return exit_code
    for r in rows[:40]:
        print(f"  {str(r.get('id', '')):34} {r.get('label', '')}")
    if len(rows) > 40:
        print(f"  +{len(rows) - 40} more -- narrow with `adk desk commands <filter>`")
    print(f"{len(rows)} command(s). Run one: adk desk run <id>")
    return 0


def _cmd_desk_run(args) -> int:
    """`adk desk run <id> [arg]` -- run one desk palette row by id."""
    import json as _json

    from adk.desk_bridge import DeskBridgeClient

    try:
        exit_code, result = DeskBridgeClient().run_command(args.id, getattr(args, "arg", None))
    except ValueError as exc:
        print(str(exc))
        return 1
    if getattr(args, "json_output", False):
        print(_json.dumps(result, indent=2))
        return exit_code
    if exit_code == 0:
        print(f"ran {args.id}" + (f" -- {result.get('label')}" if result.get("label") else ""))
    else:
        print(f"desk run {args.id}: {result.get('error', 'cannot judge')}")
    return exit_code


def _cmd_desk_desktop(args) -> int:
    """`adk desk desktop overlay|app|status` -- raise one of awdesk's two desktop
    surfaces (the aitherium.com Living Desktop over the Windows desktop, or the
    full AitherDesktop window), or report which are open."""
    import json as _json

    from adk.desk_bridge import DeskBridgeClient

    surface = getattr(args, "surface", "status") or "status"
    exit_code, result = DeskBridgeClient().call_desktop(surface)
    if getattr(args, "json_output", False):
        print(_json.dumps(result, indent=2))
        return exit_code
    if exit_code != 0:
        print(f"desktop {surface}: {result.get('error', 'cannot judge')}")
        return exit_code
    overlay = result.get("overlay") or {}
    app = result.get("app") or {}
    opened = result.get("opened")
    if opened:
        print(f"opened the {'AitherOS overlay' if opened == 'overlay' else 'AitherDesktop app'}")
    print(f"overlay: {'open' if overlay.get('open') else 'closed'}"
          f"{' (hidden)' if overlay.get('open') and not overlay.get('visible') else ''}"
          f" -- shell {overlay.get('shell') or 'Aitheros Online'}")
    print(f"app:     {'open' if app.get('open') else 'closed'} -- shell {app.get('shell')}")
    print(f"url:     {result.get('url', '')}")
    return 0


def _cmd_desk(args) -> int:
    """Handle awdesk bridge commands (command, history, fleet, desktop, commands, run)."""
    import json as _json

    from adk.desk_bridge import DeskBridgeClient

    cmd = getattr(args, "desk_command", None)
    if cmd == "fleet":
        return _cmd_desk_fleet(args)
    if cmd == "desktop":
        return _cmd_desk_desktop(args)
    if cmd == "commands":
        return _cmd_desk_commands(args)
    if cmd == "run":
        return _cmd_desk_run(args)
    if cmd == "gate":
        from adk.commands.roster_gate import cmd_desk_gate
        return cmd_desk_gate(args)
    client = DeskBridgeClient()

    if cmd == "command":
        exit_code, result = client.call_command(args.text)

        if exit_code != 0:
            if getattr(args, "json_output", False):
                print(_json.dumps(result, indent=2))
            else:
                print(f"✗ Command failed: {result.get('error', 'unknown error')}")
            return exit_code

        cmd_id = result.get("id")
        if getattr(args, "json_output", False):
            print(_json.dumps(result, indent=2))
        else:
            print(f"✓ Command sent: {cmd_id}")

        # Poll for reply if requested
        if getattr(args, "poll", False):
            exit_code, item = client.poll_command_reply(cmd_id)
            if exit_code == 0:
                reply = item.get("reply", "")
                if getattr(args, "json_output", False):
                    print(_json.dumps(item, indent=2))
                else:
                    print(f"  Reply: {reply}")
            else:
                if not getattr(args, "json_output", False):
                    print(f"✗ {item.get('error', 'timeout waiting for reply')}")
            return exit_code

        return 0

    elif cmd == "history":
        exit_code, items = client.get_history(args.limit)

        if exit_code != 0:
            if not getattr(args, "json_output", False):
                print("✗ Could not fetch history")
            return exit_code

        if getattr(args, "json_output", False):
            print(_json.dumps({"items": items}, indent=2))
        else:
            if not items:
                print("No recent commands")
            else:
                for item in items:
                    cmd_id = item.get("id", "?")
                    text = item.get("text", "?")
                    reply = item.get("reply", "")
                    reply_str = f" -> {reply}" if reply else " (pending)"
                    print(f"  {cmd_id}: {text}{reply_str}")

        return 0

    print("Usage: adk desk {command|history}")
    return 1


def _install_air_gap_guard() -> bool:
    """Install the process-wide egress guard when air-gap enforcement is on.

    Returns True when the guard is installed. Never raises: an awdk without
    ``adk.compliance.egress_guard`` simply runs unguarded.
    """
    from adk import _airgap_configured

    if "adk.compliance.air_gap" not in sys.modules and not _airgap_configured():
        return False
    try:
        from adk.compliance.egress_guard import install_if_enforced
    except ImportError:
        return False
    try:
        return bool(install_if_enforced())
    except Exception:  # noqa: BLE001 - the guard must never break the CLI
        return False


#: Verbs registered with ``add_help=False`` + a REMAINDER positional: their own
#: module parses every flag, so ``main()`` dispatches them BEFORE argparse.
_PASSTHROUGH_VERBS = {
    "decide": ("adk.decisions.cli", "main"),
    "storage": ("adk.storage_cmd", "main"),
    "family-drive": ("adk.family_drive_cli", "main"),
    "bricks": ("adk.bricks", "main"),
    "lookout": ("adk.lookout", "main"),
    "mothership": ("adk.lookout", "main"),  # the 3.8.31 spelling of lookout
    "mobile": ("adk.mobile", "main"),
    "link": ("adk.link", "main"),
    "autoupdate": ("adk.self_update", "main"),
    "discover": ("adk.discovery.cli", "main"),
    "catalog": ("adk.catalog", "cli_main"),
    "approvals": ("adk.approvals_cmd", "main"),
    "bot": ("adk.bots.cli_entry", "bot_main"),
}

_RC_VALUE_FLAGS = frozenset({
    "--name",
    "--node-class",
    "--harness-url",
    "--token-ttl-days",
    "--api-key",
    "--runtime-tier",
})


def _normalize_rc_argv(raw_argv: list[str]) -> list[str]:
    """Normalize ``adk rc`` args for ``adk.rc.main`` without rejecting unknown flags/subcommands."""
    sub_idx: int | None = None
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in _RC_VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(f + "=") for f in _RC_VALUE_FLAGS):
            i += 1
            continue
        if tok in ("status", "off"):
            sub_idx = i
            break
        i += 1
    if sub_idx is not None and sub_idx > 0:
        return [raw_argv[sub_idx], *raw_argv[:sub_idx], *raw_argv[sub_idx + 1:]]
    return list(raw_argv)


def main():
    # GENERATED repo-state intercept (gen_aw_doctor.py) -- do not edit
    _sv = locals().get("argv")
    _repo_argv = list(_sv if _sv is not None else sys.argv[1:])
    _repo_env = os.environ.get("AW_REPO_STATE", "").strip().lower() not in ("", "0", "false", "no")
    if "--repo-state" in _repo_argv or _repo_env:
        try:
            from awgit import state as _aw_state
        except Exception:
            _aw_state = None
        if _aw_state is not None and _aw_state.cli_banner(_repo_argv):
            return 0
    # Air gap (AFRL G10): patch every egress choke point BEFORE any subcommand
    # builds a client. `import adk` already autoinstalls; this is the explicit,
    # checkable call (AWK006). A missing guard module never breaks the CLI.
    _install_air_gap_guard()
    global _cached_parser
    # Windows consoles default to a legacy code page (cp1252) that cannot encode
    # the Unicode glyphs (arrows, box-drawing, emoji) the CLI prints — which
    # otherwise crashes commands like `adk login` with UnicodeEncodeError AFTER
    # they have already done their real work. Make all stdout/stderr writes
    # encoding-safe up front (errors="replace" degrades an unencodable glyph to
    # "?" instead of aborting). No-op where the stream can't be reconfigured.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass
    if len(sys.argv) >= 2 and sys.argv[1] == "pack":
        _pargs = sys.argv[2:]
        _awpack_only = {
            "repo", "subscribe", "unsubscribe", "check", "upgrade",
            "hold", "unhold", "rollback", "build-ui", "--config", "--state-dir",
        }
        _first = _pargs[0] if _pargs else ""
        _is_awpack = (
            _first in _awpack_only
            or (_first == "publish" and "--index" in _pargs)
            or (_first == "keygen" and "--out" in _pargs)
            or (_first == "list" and any(f in _pargs for f in ("--subscribed", "--kind", "--json")))
        )
        if _is_awpack:
            from .pack_manager_cli import main as _awpack_main
            sys.exit(_awpack_main(_pargs, prog="adk pack"))

    if len(sys.argv) >= 2 and sys.argv[1] == "up":
        _up_args = sys.argv[2:]
        _prog_stem = Path(sys.argv[0]).stem.lower() if sys.argv else ""
        _stack_up_flags = {
            "--profile", "--json", "--status", "--down",
            "--no-tui", "--tui", "--no-daemons", "--no-agents", "--repo",
        }
        _legacy_up_flags = {
            "--identity", "--no-tenant-persona", "--brain-pack", "--name",
            "--provider", "--model", "--port", "--yes", "--non-interactive",
            "--foreground", "--no-persist", "--force", "--offline",
            "--no-register", "--no-room", "--require-register", "--token",
            "--auth-token", "--passphrase", "--pin", "--email", "--approve",
            "--portal", "--login-url", "--register-url", "--reach",
        }
        _has_stack_flag = any(
            a in _stack_up_flags or a.startswith("--profile=") or a.startswith("--repo=")
            for a in _up_args
        )
        _has_legacy_flag = any(
            a in _legacy_up_flags or any(a.startswith(f"{f}=") for f in _legacy_up_flags)
            for a in _up_args
        )
        if (
            (_prog_stem == "awdk" and not _has_legacy_flag and not any(a in ("-h", "--help") for a in _up_args))
            or (_has_stack_flag and not _has_legacy_flag)
        ):
            from adk import default_stack as _ds
            _sp = argparse.ArgumentParser(
                prog="awdk up",
                description="Bring up the default awdk + awsh stack with zero configuration",
            )
            _sp.add_argument("--dry-run", action="store_true", help="Plan and probe without starting daemons")
            _sp.add_argument("--status", action="store_true", help="Read-only health check of the default stack")
            _sp.add_argument("--down", action="store_true", help="Stop managed daemons")
            _sp.add_argument("--json", dest="json_output", action="store_true", help="Emit machine-readable JSON")
            _sp.add_argument("--profile", choices=list(_ds.VALID_PROFILES), default="standard", help="Stack profile")
            _sp.add_argument("--no-tui", action="store_true", help="Do not launch interactive awsh TUI")
            _sp.add_argument("--tui", action="store_true", help="Force launching interactive awsh TUI")
            _sp.add_argument("--no-daemons", action="store_true", help="Skip starting background daemons")
            _sp.add_argument("--no-agents", action="store_true", help="Skip syncing agent plugins")
            _sp.add_argument("--repo", default="", help="Workspace repository root")
            sys.exit(_ds.cmd_stack_up(_sp.parse_args(_up_args)))

    # A pass-through verb owns its own parser, so hand it the raw argv before
    # the big one runs. argparse.REMAINDER cannot do this job: it only begins
    # capturing after a positional, so a LEADING flag (`adk lookout --help`) is
    # parsed as an unknown option of this parser and exits 2 before the verb
    # ever sees it. Measured 2026-09-30: bricks/lookout/mobile/link all died
    # that way because only decide/storage were listed here. The table is the
    # one list; tests/test_cli_passthrough_verbs.py fails when a subparser is
    # registered with add_help=False and is missing from it.
    if len(sys.argv) > 1 and sys.argv[1] in _PASSTHROUGH_VERBS:
        import importlib
        _mod, _fn = _PASSTHROUGH_VERBS[sys.argv[1]]
        sys.exit(getattr(importlib.import_module(_mod), _fn)(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "rc":
        _rc_raw = list(sys.argv[2:])
        _is_rc_help = _rc_raw in (["-h"], ["--help"]) or (
            len(_rc_raw) >= 2
            and _rc_raw[0] in ("status", "off")
            and set(_rc_raw[1:]).issubset({"-h", "--help"})
        )
        if not _is_rc_help:
            from adk.rc import main as rc_main
            sys.exit(rc_main(_normalize_rc_argv(_rc_raw)))

    if len(sys.argv) > 1 and sys.argv[1] == "agents":
        _agents_parser = argparse.ArgumentParser(prog="adk")
        _register_agents_parser(_agents_parser.add_subparsers(dest="command"))
        args = _agents_parser.parse_args(sys.argv[1:])
        _check_for_updates()
        sys.exit(cmd_agents(args))

    parser = _GroupedArgumentParser(
        prog="adk",
        description="AitherADK — Build AI agent fleets with any LLM backend",
    )
    # The public bootstrap (aitherium.com/AGENTS.md) verifies an install with
    # `adk --version`; without this flag argparse exits 2 on a good install.
    from adk import __version__ as _adk_version
    parser.add_argument("--version", action="version", version=f"adk {_adk_version}")
    parser.add_argument(
        "--self-test", "--selftest", dest="self_test", action="store_true",
        help="Run offline CLI and package self-test",
    )
    sub = parser.add_subparsers(dest="command")
    _register_commands(sub)
    _cached_parser = parser

    args = parser.parse_args()
    if getattr(args, "self_test", False):
        sys.exit(_cli_self_test())

    # Non-blocking update check (once per day)
    _check_for_updates()

    if args.command == "start":
        sys.exit(cmd_start(args))
    elif args.command == "init":
        sys.exit(cmd_init(args))
    elif args.command == "new":
        sys.exit(cmd_new(args))
    elif args.command == "run":
        cmd_run(args)
    elif args.command == "image":
        cmd_image(args)
    elif args.command == "up":
        sys.exit(cmd_up(args))
    elif args.command == "sandbox":
        sys.exit(cmd_sandbox(args))
    elif args.command == "patterns":
        from adk.patterns import cmd_patterns
        sys.exit(cmd_patterns(args))
    elif args.command == "embed":
        from adk.cloud_memory import cmd_embed
        sys.exit(cmd_embed(args))
    elif args.command == "kb":
        from adk.cloud_memory import cmd_kb
        sys.exit(cmd_kb(args))
    elif args.command == "memory":
        from adk.cloud_memory import cmd_memory
        sys.exit(cmd_memory(args))
    elif args.command == "spec":
        from adk.toolpacks.specflow.cli import cmd_spec
        sys.exit(cmd_spec(args))
    elif args.command == "publish-preflight":
        from .toolpacks.publish_preflight.tools import (
            publish_diagnose_failure, publish_preflight)
        if args.diagnose:
            print(publish_diagnose_failure(args.diagnose))
        else:
            out = publish_preflight(args.path, args.import_name)
            print(out)
            # Exit non-zero on a refusal so a caller can gate on it. A
            # preflight that reports failure and exits 0 is advice, not a check.
            import json as _json
            if _json.loads(out).get("status") != "success":
                return 1
    elif args.command == "bonsai-local":
        sys.exit(cmd_bonsai_local(args))
    elif args.command == "down":
        sys.exit(cmd_down(args))
    elif args.command == "reregister":
        sys.exit(cmd_reregister(args))
    elif args.command == "stack":
        sys.exit(cmd_stack(args))
    elif args.command == "ssh":
        sys.exit(cmd_ssh(args))
    elif args.command == "ssh-cert":
        sys.exit(cmd_ssh_cert(args))
    elif args.command == "wizard":
        if getattr(args, "gui", False):
            from adk.shell.gui_wizard import main as _gui_main
            gui_argv = ["--auto"] if getattr(args, "yes", False) else []
            sys.exit(_gui_main(gui_argv))
        from adk.setup_cli import cmd_wizard
        sys.exit(cmd_wizard(args))
    elif args.command == "register":
        sys.exit(cmd_register(args))
    elif args.command == "home":
        from adk.home.cli import cmd_home
        sys.exit(cmd_home(args))
    elif args.command == "awconnect":
        from adk.awconnect_setup import cmd_awconnect
        sys.exit(cmd_awconnect(args))
    elif args.command == "learn":
        from adk.learn_cli import cmd_learn
        sys.exit(cmd_learn(args))
    elif args.command == "connectors":
        from adk.connectors_cli import cmd_connectors
        sys.exit(cmd_connectors(args))
    elif args.command == "bonsai":
        from adk.bonsai_phone import cmd_bonsai
        sys.exit(cmd_bonsai(args))
    elif args.command == "pool":
        from adk.commands.pool import cmd_pool
        sys.exit(cmd_pool(args))
    elif args.command == "login":
        sys.exit(cmd_login(args))
    elif args.command == "pair":
        from adk.node_pairing import cmd_pair
        sys.exit(cmd_pair(args))
    elif args.command == "pair-mode":
        from adk.lan_pair import cmd_pair_mode
        sys.exit(cmd_pair_mode(args))
    elif args.command == "onboard-remote":
        from adk.remote_onboard import cmd_onboard_remote
        sys.exit(cmd_onboard_remote(args))
    elif args.command == "whoami":
        sys.exit(cmd_whoami(args))
    elif args.command == "logout":
        sys.exit(cmd_logout(args))
    elif args.command in ("balance", "wallet"):
        sys.exit(cmd_balance(args))
    elif args.command == "ambient":
        sys.exit(cmd_ambient(args))
    elif args.command == "x-session":
        sys.exit(cmd_x_session(args))
    elif args.command == "decide":
        from adk.decisions.cli import main as decide_main
        sys.exit(decide_main(args.decide_args))
    elif args.command == "bricks":
        from adk.bricks import main as bricks_main
        sys.exit(bricks_main(args.bricks_args))
    elif args.command in ("lookout", "mothership"):
        from adk.lookout import main as lookout_main
        sys.exit(lookout_main(args.lookout_args))
    elif args.command == "discover":
        from adk.discovery.cli import main as discover_main
        sys.exit(discover_main(args.discover_args))
    elif args.command == "mobile":
        from adk.mobile import main as mobile_main
        sys.exit(mobile_main(args.mobile_args))
    elif args.command == "link":
        from adk.link import main as link_main
        sys.exit(link_main(args.link_args))
    elif args.command == "harness":
        from adk.harnesses.cli import cmd_shell
        sys.exit(cmd_shell(args))
    elif args.command == "claude-model":
        from adk.claude_model_profiles import cmd_claude_model
        sys.exit(cmd_claude_model(args))
    elif args.command == "claude-account":
        from adk.claude_accounts import cmd_claude_account
        sys.exit(cmd_claude_account(args))
    elif args.command == "claude":
        from adk.claude_runner import cmd_claude
        sys.exit(cmd_claude(args))
    elif args.command == "antigravity":
        from adk.antigravity_setup import cmd_antigravity
        sys.exit(cmd_antigravity(args))
    elif args.command == "agent-prompt":
        from adk.agent_prompt import cmd_agent_prompt
        sys.exit(cmd_agent_prompt(args))
    elif args.command == "connect":
        sys.exit(cmd_connect(args))
    elif args.command == "setup":
        from adk.setup_cli import cmd_setup
        sys.exit(cmd_setup(args))
    elif args.command == "setup-all":
        from adk.bootstrap_cli import cmd_setup_all
        sys.exit(cmd_setup_all(args))
    elif args.command == "ui":
        sys.exit(cmd_ui(args))
    elif args.command == "agents":
        sys.exit(cmd_agents(args))
    elif args.command == "agent":
        sys.exit(cmd_agent(args))
    elif args.command == "chat":
        sys.exit(cmd_chat(args))
    elif args.command == "invoke":
        sys.exit(cmd_invoke(args))
    elif args.command == "aeon":
        sys.exit(cmd_aeon(args))
    elif args.command == "create-app":
        sys.exit(cmd_create_app(args))
    elif args.command == "deploy":
        component = getattr(args, "component", None)
        if component == "agent":
            # --tenant or --from triggers download+run mode (deploy TO this machine)
            if getattr(args, "tenant", None) or getattr(args, "from_url", None):
                from adk.deploy import cmd_deploy_tenant_agent
                sys.exit(cmd_deploy_tenant_agent(args))
            else:
                sys.exit(cmd_deploy(args))
        else:
            from adk.deploy import cmd_deploy_component
            sys.exit(cmd_deploy_component(args))
    elif args.command == "workspace":
        sys.exit(cmd_workspace(args))
    elif args.command == "onboard":
        sys.exit(cmd_onboard(args))
    elif args.command == "enroll":
        sys.exit(cmd_enroll(args))
    elif args.command == "devices":
        from adk.devices import cmd_devices
        sys.exit(cmd_devices(args))
    elif args.command == "operator":
        from adk.operator_cli import cmd_operator
        sys.exit(cmd_operator(args))
    elif args.command == "bot":
        from adk.bots.cli_entry import bot_main
        bot_argv = sys.argv[2:] if (len(sys.argv) > 1 and sys.argv[1] == "bot") else (
            [args.verb] if getattr(args, "verb", None) else []
        )
        sys.exit(bot_main(bot_argv))
    elif args.command == "rc":
        from adk.rc import main as rc_main
        rc_cmd = getattr(args, "rc_command", None)
        rc_argv: list[str] = []
        if rc_cmd == "status":
            rc_argv.append("status")
            if getattr(args, "json", False):
                rc_argv.append("--json")
            if getattr(args, "harness_url", None) is not None:
                rc_argv += ["--harness-url", args.harness_url]
        elif rc_cmd == "off":
            rc_argv.append("off")
            if getattr(args, "harness_url", None) is not None:
                rc_argv += ["--harness-url", args.harness_url]
        else:
            if getattr(args, "name", None) is not None:
                rc_argv += ["--name", args.name]
            if getattr(args, "node_class", None) is not None:
                rc_argv += ["--node-class", args.node_class]
            if getattr(args, "harness_url", None) is not None:
                rc_argv += ["--harness-url", args.harness_url]
            if getattr(args, "token_ttl_days", 30) != 30:
                rc_argv += ["--token-ttl-days", str(args.token_ttl_days)]
            if getattr(args, "api_key", None) is not None:
                rc_argv += ["--api-key", args.api_key]
            if getattr(args, "once", False):
                rc_argv.append("--once")
            if getattr(args, "runtime_tier", None) is not None:
                rc_argv += ["--runtime-tier", args.runtime_tier]
            if getattr(args, "zero_libc", None):
                rc_argv.append("--zero-libc")
        sys.exit(rc_main(rc_argv))
    elif args.command == "host":
        sys.exit(cmd_host(args))
    elif args.command == "integrate":
        sys.exit(cmd_integrate(args))
    elif args.command == "teleport":
        from adk.commands.teleport import cmd_teleport
        sys.exit(cmd_teleport(args))
    elif args.command == "publish":
        sys.exit(cmd_publish(args))
    elif args.command == "index":
        sys.exit(cmd_index(args))
    elif args.command == "test":
        sys.exit(cmd_test(args))
    elif args.command == "status":
        sys.exit(cmd_status(args))
    elif args.command == "admin":
        sys.exit(cmd_admin(args))
    elif args.command == "relay":
        sys.exit(cmd_relay(args))
    elif args.command == "backend":
        sys.exit(cmd_backend(args))
    elif args.command == "models":
        from adk.models.cli import run as _models_run
        sys.exit(_models_run(args))
    elif args.command == "keys":
        sys.exit(cmd_keys(args))
    elif args.command == "secret":
        sys.exit(cmd_secret(args))
    elif args.command == "vault":
        if getattr(args, "vault_command", None) == "audit":
            from adk.vault_audit import cmd_audit
            sys.exit(cmd_audit(args))
        from adk import vault_lockbox
        sys.exit(vault_lockbox.dispatch(args))
    elif args.command == "voice":
        sys.exit(cmd_voice(args))
    elif args.command == "routing":
        sys.exit(cmd_routing(args))
    elif args.command == "kvholder":
        from adk.kvholder_cli import run as _run_kvholder
        sys.exit(_run_kvholder(args))
    elif args.command == "join":
        if getattr(args, "workspace", None) is not None:
            from adk.invite_enroll import run_workspace_join
            sys.exit(run_workspace_join(args.workspace, label=args.label or ""))
        from adk.commands.join import cmd_join
        sys.exit(cmd_join(args))
    elif args.command == "approvals":
        from adk.commands.approvals import cmd_approvals
        sys.exit(cmd_approvals(args))
    elif args.command == "mesh":
        sys.exit(cmd_mesh(args))
    elif args.command == "volunteer":
        sys.exit(cmd_volunteer(args))
    elif args.command == "intel":
        from adk.commands.intel import cmd_intel
        sys.exit(cmd_intel(args))
    elif args.command == "costs":
        sys.exit(cmd_costs(args))
    elif args.command == "tools":
        sys.exit(cmd_tools(args))
    elif args.command == "quickstart":
        sys.exit(cmd_quickstart(args))
    elif args.command == "quickstart-local":
        sys.exit(cmd_quickstart_local(args))
    elif args.command == "backup":
        sys.exit(cmd_backup(args))
    elif args.command == "ingest":
        sys.exit(cmd_ingest(args))
    elif args.command == "tenant":
        from adk.tenant_watch import cmd_tenant
        sys.exit(cmd_tenant(args))
    elif args.command == "feedback":
        from adk.support_report import cmd_support
        sys.exit(cmd_support(args))
    elif args.command == "kb":
        from adk.cli_knowledge import cmd_kb
        sys.exit(cmd_kb(args))
    elif args.command == "embed":
        from adk.cli_knowledge import cmd_embed
        sys.exit(cmd_embed(args))
    elif args.command == "rea":
        try:
            from adk.cli_rea import cmd_rea
        except ImportError as exc:
            print(f"Error: REA CLI module is not installed ({exc})", file=sys.stderr)
            sys.exit(2)
        sys.exit(cmd_rea(args))
    elif args.command == "disconnect":
        sys.exit(cmd_disconnect(args))
    elif args.command in ("modelforge", "model-forge", "aitherbench", "bench-saas", "eject"):
        from adk.forge_bench_cli import cmd_forge_bench_eject
        sys.exit(cmd_forge_bench_eject(args))
    elif args.command in ("aithercore", "local"):
        from adk.aithercore_local import cmd_aithercore
        sys.exit(cmd_aithercore(args))
    elif args.command == "workflow":
        from adk.cli_workflow_mirror import cmd_workflow
        sys.exit(cmd_workflow(args))
    elif args.command == "jobs":
        sys.exit(cmd_jobs(args))
    elif args.command == "doctor":
        from adk.doctor import cmd_doctor
        sys.exit(cmd_doctor(args))
    elif args.command == "baseline":
        from adk.baseline import main as _baseline_main
        sys.exit(_baseline_main(args))
    elif args.command == "tui":
        sys.exit(cmd_tui(args))
    elif args.command == "gobbonet":
        from adk.packs.gobbonet.launch import cmd_gobbonet
        sys.exit(cmd_gobbonet(args))
    elif args.command == "gateway":
        from adk.gateway_process import cmd_gateway
        sys.exit(cmd_gateway(args))
    elif args.command == "cron":
        sys.exit(_cmd_cron(args))
    elif args.command in ("addon", "component", "components"):
        sys.exit(_cmd_addon(args))
    elif args.command == "install":
        sys.exit(cmd_install(args))
    elif args.command == "packs":
        sys.exit(cmd_packs(args))
    elif args.command == "contribute":
        sys.exit(cmd_contribute(args))
    elif args.command == "pack":
        sys.exit(_cmd_pack(args))
    elif args.command == "fleet":
        if getattr(args, "fleet_command", None) == "scan":
            from adk.lan_discovery import cmd_scan
            sys.exit(cmd_scan(args))
        from adk.commands.fleet_verbs import FLEET_VERBS as _MACHINE_FLEET_VERBS
        if getattr(args, "fleet_command", None) in _MACHINE_FLEET_VERBS:
            from adk.commands.fleet_verbs import cmd_fleet_verb
            sys.exit(cmd_fleet_verb(args))
        sys.exit(_cmd_fleet(args))
    elif args.command == "gpu":
        from adk.commands.fleet_verbs import cmd_gpu
        sys.exit(cmd_gpu(args))
    elif args.command == "inference":
        from adk.commands.fleet_verbs import cmd_inference
        sys.exit(cmd_inference(args))
    elif args.command == "desk":
        sys.exit(_cmd_desk(args))
    elif args.command == "instance":
        sys.exit(_cmd_instance(args))
    elif args.command == "skills":
        sys.exit(_cmd_skills(args))
    elif args.command == "soul":
        sys.exit(_cmd_soul(args))
    elif args.command == "doc":
        from adk.doc import cmd_doc
        sys.exit(cmd_doc(args))
    elif args.command == "mcp":
        mcp_cmd = getattr(args, "mcp_command", None)
        if mcp_cmd == "serve":
            from adk.mcp_stdio import cmd_mcp_serve
            sys.exit(cmd_mcp_serve(args))
        elif mcp_cmd == "config":
            from adk.mcp_stdio import cmd_mcp_config
            sys.exit(cmd_mcp_config(args))
        elif mcp_cmd == "setup":
            sys.exit(_cmd_mcp_setup(args))
        elif mcp_cmd == "node":
            sys.exit(_cmd_mcp_node(args))
        elif mcp_cmd == "status":
            sys.exit(_cmd_mcp_status(args))
        elif mcp_cmd == "sync-routed":
            from pathlib import Path as _Path
            import json as _json
            from adk.mcp_setup import sync_routed_mcp_all_harnesses

            targets = [t.strip() for t in (getattr(args, "targets", "") or "").split(",") if t.strip()] or None
            res = sync_routed_mcp_all_harnesses(
                home=_Path(args.home) if getattr(args, "home", "") else None,
                repo_root=_Path(args.repo) if getattr(args, "repo", "") else None,
                python_exe=getattr(args, "python_exe", "") or None,
                bridge_script=getattr(args, "bridge_script", "") or None,
                awdelegate_script=getattr(args, "awdelegate_script", "") or None,
                routed=not getattr(args, "flat", False),
                win_style=True if getattr(args, "win_style", False) else None,
                targets=targets,
                dry_run=getattr(args, "dry_run", False),
            )
            if getattr(args, "json", False):
                print(_json.dumps(res, indent=2))
            else:
                for name, info in sorted(res.get("harnesses", {}).items()):
                    print(f"  {info['status']:12s} {name:12s} -> {info['path']} (routed={info['routed']})")
                if not res.get("harnesses"):
                    print("  no target harness configs detected")
            sys.exit(0)
        else:
            print("Usage: adk mcp [serve|config|setup|node|status|sync-routed]")
            print()
            print("  serve        Start stdio MCP server (pipe into Claude Code)")
            print("  config       Print MCP client configuration JSON")
            print("  setup        Generate IDE config for MCP gateway (OAuth-first)")
            print("  node         Start lightweight local MCP server")
            print("  status       Check MCP gateway connectivity and tier")
            print("  sync-routed  Wire routed AitherOS MCP across all detected coding agents & IDEs")
            sys.exit(1)
    elif args.command == "eval":
        import asyncio
        eval_cmd = getattr(args, "eval_command", None)
        if eval_cmd == "tools":
            from adk.evalharness.cli import cmd_eval_tools
            sys.exit(asyncio.run(cmd_eval_tools(args)))
        elif eval_cmd == "pack":
            from adk.evalharness.cli import cmd_eval_pack
            sys.exit(asyncio.run(cmd_eval_pack(args)))
        elif eval_cmd == "self-test":
            from adk.evalharness.cli import cmd_eval_self_test
            sys.exit(asyncio.run(cmd_eval_self_test(args)))
        elif eval_cmd == "arc":
            from adk.commands.eval_arc import cmd_eval_arc
            sys.exit(cmd_eval_arc(args))
        else:
            print("Usage: adk eval [tools|pack|self-test|arc]")
            print()
            print("  tools      Evaluate all available tools on a gateway")
            print("  pack       Evaluate a specific pack's declared tools")
            print("  self-test  Run offline self-test (proves it can fail)")
            print("  arc        ARC-AGI-3 suite scored by RHAE")
            sys.exit(1)
    elif args.command == "acp":
        acp_cmd = getattr(args, "acp_command", None)
        if acp_cmd == "serve":
            sys.exit(_cmd_acp_serve(args))
        elif acp_cmd == "login":
            sys.exit(_cmd_acp_login(args))
        elif acp_cmd == "connect":
            sys.exit(_cmd_acp_connect(args))
        elif acp_cmd == "prompt":
            sys.exit(_cmd_acp_prompt(args))
        elif acp_cmd == "list-sessions":
            sys.exit(_cmd_acp_list_sessions(args))
        elif acp_cmd == "config":
            sys.exit(_cmd_acp_config(args))
        else:
            print("Usage: adk acp [serve|login|connect|prompt|list-sessions|config]")
            print()
            print("  serve          Serve an AitherOS agent to ACP editors (JetBrains/Zed/...)")
            print("  login          Interactive AitherIdentity sign-in (ACP Terminal Auth)")
            print("  connect        Connect to an external ACP agent and report its identity")
            print("  prompt         Prompt an external ACP agent once and print its reply")
            print("  list-sessions  List an external ACP agent's sessions")
            print("  config <ide>   Emit editor config that runs `adk acp serve`")
            sys.exit(1)
    elif args.command == "shell":
        from adk.shell_launcher import cmd_shell
        sys.exit(cmd_shell(args))
    elif args.command == "platform":
        # Delegate to the internal platform CLI (relocated to aither-platform package)
        try:
            from aither_platform.cli import main as platform_main
            # Replace sys.argv so the platform CLI parses its own args
            sys.argv = ["adk-platform"] + (args.platform_args or [])
            platform_main()
        except ImportError:
            print("Platform toolkit not available (internal AitherOS builds only).")
            sys.exit(1)
    elif args.command == "listen":
        sys.exit(_cmd_listen(args))
    elif args.command == "sync":
        sys.exit(cmd_sync(args))
    elif args.command == "grid":
        sys.exit(cmd_grid(args))
    elif args.command == "license":
        sys.exit(cmd_license(args))
    elif args.command == "explore":
        sys.exit(cmd_explore(args))
    elif args.command == "upgrade":
        sys.exit(cmd_upgrade(args))
    elif args.command == "support":
        print("\n  AitherADK Support")
        print("  " + "=" * 40)
        print("  Docs:      https://github.com/Aitherium/awdk")
        print("  Discord:   https://discord.gg/aitherium")
        print("  Issues:    https://github.com/Aitherium/awdk/issues")
        print("  Portal:    https://api.aitherium.com")
        print("  Email:     support@aitherium.com")
        print()
        sys.exit(0)
    elif args.command == "forge":
        sys.exit(cmd_forge(args))
    elif args.command == "notebook":
        sys.exit(cmd_notebook(args))
    elif args.command == "mail":
        from adk.commands.mail import cmd_mail
        sys.exit(cmd_mail(args))
    elif args.command == "briefs":
        from adk.commands.briefs import cmd_briefs_list, cmd_briefs_show

        brief_cmd = getattr(args, "briefs_command", None)
        if brief_cmd == "show":
            sys.exit(cmd_briefs_show(args))
        sys.exit(cmd_briefs_list(args))
    elif args.command == "solve":
        from adk.commands.solve import cmd_solve
        sys.exit(cmd_solve(args))
    elif args.command == "fusion":
        sys.exit(cmd_fusion(args))
    elif args.command == "bench":
        from adk.commands.bench_calibrate import cmd_bench
        sys.exit(cmd_bench(args))
    elif args.command in ("awrouter", "router", "aither-router"):
        try:
            from adk.commands.router import cmd_router
            sys.exit(cmd_router(args))
        except ImportError as exc:
            print(f"awdk awrouter is unavailable in this build: {exc}", file=sys.stderr)
            sys.exit(1)
    elif args.command == "spend":
        from adk.commands.spend import cmd_spend
        sys.exit(cmd_spend(args))
    elif args.command == "free-cloud":
        from adk.commands.free_cloud import cmd_free_cloud
        sys.exit(cmd_free_cloud(args))
    elif args.command == "auth":
        from adk.commands.auth import cmd_auth
        sys.exit(cmd_auth(args))
    elif args.command == "crypto":
        from adk.commands.crypto import cmd_crypto
        sys.exit(cmd_crypto(args))
    elif args.command == "fleet-host":
        from adk.commands.fleet_host import cmd_fleet_host
        sys.exit(cmd_fleet_host(args))
    elif args.command == "wm":
        wm_cmd = getattr(args, "wm_command", None)
        if wm_cmd == "status":
            from adk.commands.wm import cmd_wm_status
            sys.exit(cmd_wm_status(args))
        elif wm_cmd == "inspect":
            from adk.commands.wm import cmd_wm_inspect
            sys.exit(cmd_wm_inspect(args))
        elif wm_cmd == "train":
            from adk.commands.wm import cmd_wm_train
            sys.exit(cmd_wm_train(args))
        elif wm_cmd == "reset":
            from adk.commands.wm import cmd_wm_reset
            sys.exit(cmd_wm_reset(args))
        elif wm_cmd == "dream":
            from adk.commands.wm_dream import cmd_wm_dream
            sys.exit(cmd_wm_dream(args))
        elif wm_cmd == "system":
            from adk.commands.wm_system import cmd_wm_system
            sys.exit(cmd_wm_system(args))
        else:
            print("Usage: adk wm [status|inspect|train|reset|dream]")
            print()
            print("  status    List all agents with checkpoints")
            print("  inspect   Show learned effects for an agent")
            print("  train     Force a bootstrap/refit now")
            print("  reset     Delete checkpoint + transitions")
            print("  dream     What CNS / the Prospector / ARC imagines next")
            sys.exit(1)
    elif args.command == "train":
        sys.exit(_cmd_train(args))
    elif args.command == "graph":
        from adk.selfgraph.cli import cmd_graph
        sys.exit(cmd_graph(args))
    elif args.command == "vs":
        try:
            from adk.commands.vs import cmd_vs
            sys.exit(cmd_vs(args))
        except ImportError as exc:
            print(f"adk vs is unavailable in this build: {exc}", file=sys.stderr)
            sys.exit(1)
    elif args.command is None:
        # No command — default to start
        args.path = "."
        sys.exit(cmd_start(args))
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
