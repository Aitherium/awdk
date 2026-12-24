# Iris x Eusyra Creator Studio (`iris-studio`)

`iris-studio` · version `0.1.0` · Apache-2.0 (`awpack/packs/iris-studio`)  
Operator edition: `packs/iris.creator-studio` (adds local `0600` license mint/list/approve/revoke tools)

## Install

```bash
adk pack validate ./awpack/packs/iris-studio
adk pack build ./awpack/packs/iris-studio -o ./dist
adk pack install ./dist/iris-studio-0.1.0.tar.gz
adk pack enable iris-studio
```

## Tools

| Tool | Scope | Endpoint |
|---|---|---|
| `iris_studio_engines` | Public | `GET /api/studio/engines` |
| `iris_studio_generate_art` | Creator License | `POST /api/studio/art/generate` |
| `iris_studio_generate_music` | Creator License | `POST /api/studio/music/generate` |
| `iris_studio_generate_music_video` | Creator License | `POST /api/studio/music-video/generate` |
| `iris_studio_job_status` | Creator License | `GET /api/studio/jobs/{job_id}` |
| `iris_studio_list_jobs` | Creator License | `GET /api/studio/jobs` |
| `iris_studio_mcp_config` | Local helper | Emits `.mcp.json` for `https://iris.a30.run/mcp` & `https://pair.aitherium.com` |

## MCP & Pairing Endpoints

- **Studio MCP (Streamable HTTP):** `https://iris.a30.run/mcp`
- **Agent Pairing Portal:** `https://pair.aitherium.com`
- **WebMCP Scripts:** `https://iris.a30.run/webmcp.js`, `https://iris.aitherium.com/webmcp.js`
