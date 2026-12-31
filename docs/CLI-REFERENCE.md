<!-- GENERATED FILE — DO NOT EDIT BY HAND.

Produced by `scripts/gen_cli_reference.py` from the live argparse tree, which is
the same introspection AitherShell uses for slash commands. Edit the parser in
`adk/cli.py` and regenerate:

    python scripts/gen_cli_reference.py

A hand edit here is reverted by the next run, and CI diffs this file against a
fresh generation.
-->

# `adk` command reference

Every top-level command, generated from the parser itself — so this cannot
describe a command that does not exist, and cannot omit one that does.

Run `adk <command> --help` for the authoritative, always-current detail.


**176 commands.**

| command | what it does |
|---|---|
| [`adk acp`](#adk-acp) | Agent Client Protocol: serve an agent to ACP editors, or drive an external ACP agent |
| [`adk addon`](#adk-addon) | Manage self-hosted addons / components (Qdrant, RAG, awgym, awdesk, ...) |
| [`adk admin`](#adk-admin) | Platform administration & ADAC script generator (directory, appliances, workflows, invites) |
| [`adk aeon`](#adk-aeon) | Multi-agent group chat |
| [`adk agent`](#adk-agent) | Run/manage host-tier agent loops (run, list, status, stop) |
| [`adk agent-prompt`](#adk-agent-prompt) | Print the setup prompt for AI coding agents |
| [`adk agents`](#adk-agents) | Discover agents in the mesh (ls) |
| [`adk aither-router`](#adk-aither-router) |  |
| [`adk aitherbench`](#adk-aitherbench) | AitherBench SaaS: run 14-dim hard-oracle + batch=1 silicon benchmarks and fetch signed scorecards |
| [`adk aithercore`](#adk-aithercore) | Auto-setup & run AitherCore (3B/8B/14B) locally via Docker/Podman and drive it with awsh |
| [`adk ambient`](#adk-ambient) | Make the agent an expert on what you're doing in this terminal |
| [`adk antigravity`](#adk-antigravity) | Install and audit the Google Antigravity AitherOS integration (setup/doctor) |
| [`adk approvals`](#adk-approvals) | List/approve/deny A2A permission cards blocking federated agents |
| [`adk auth`](#adk-auth) | Approve device logins and authenticate external OAuth providers |
| [`adk autoupdate`](#adk-autoupdate) | opt in/out of daemons restarting onto validated new code (status\|on\|off\|apply) |
| [`adk awconnect`](#adk-awconnect) | Install / check the Awconnect browser extension |
| [`adk awrouter`](#adk-awrouter) | Zero-Docker local multi-model router (awrouter; aliases: router, aither-router) |
| [`adk awzeal`](#adk-awzeal) | Local awzeal inference, LoRA hotload & agent launcher (start\|status\|models\|lora) |
| [`adk backend`](#adk-backend) | Manage LLM backends (list, set, test, switch, status) |
| [`adk backup`](#adk-backup) | Backup all agent data (memory, graphs, config) |
| [`adk balance`](#adk-balance) | Your Aitherium wallet: balance, bought/earned/spent, how to buy |
| [`adk baseline`](#adk-baseline) | Report the ready-to-code component baseline (--json, --sync) |
| [`adk bench`](#adk-bench) | Empirical model benchmarking and capability-profile calibration |
| [`adk bench-saas`](#adk-bench-saas) |  |
| [`adk bonsai`](#adk-bonsai) | Small on-device Bonsai model (llama.cpp, CPU; phone-friendly) |
| [`adk bonsai-local`](#adk-bonsai-local) | Run a Bonsai model on your own computer (:8090), natively — any size, GPU or CPU, no container needed |
| [`adk bot`](#adk-bot) | Scaffold, validate, dev-serve, chat, verify (awseal.json), and deploy (awzeal/zero-libc, awrun confinement) Gemini/OpenAI bots |
| [`adk brain`](#adk-brain) | Compile and inspect Tenant Company Brain cartridges (Genesis :8001 or --local) |
| [`adk bricks`](#adk-bricks) | Aither World bricks and the awnix OS — list, outdated, upgrade (tested, auto-rollback), rollback |
| [`adk briefs`](#adk-briefs) | List and read executive briefs |
| [`adk business`](#adk-business) | Aither Business Desk — non-technical business flavor, AitherOne, AitherCore local models, .WORKFORCE twins & Claude migration |
| [`adk byok`](#adk-byok) | Unified BYOK frontier key vault, masked status, and awsh/byok-starter sync |
| [`adk catalog`](#adk-catalog) | Browse and install catalog entries: packs, agents, bundles (list \| get \| install) |
| [`adk chat`](#adk-chat) | Chat with a mesh agent by name (adk chat <agent> [msg]) |
| [`adk claude`](#adk-claude) | Run scoped headless Claude Code subagents (serve/spawn/runs/kill) |
| [`adk claude-account`](#adk-claude-account) | Manage multiple Claude Code (Anthropic) account profiles |
| [`adk claude-model`](#adk-claude-model) | Switch Claude Code between DeepSeek, Kimi, local AitherOS models, and Anthropic |
| [`adk component`](#adk-component) |  |
| [`adk components`](#adk-components) |  |
| [`adk connect`](#adk-connect) | Connect a workspace or coding harness via routed MCP, or join mesh |
| [`adk connectors`](#adk-connectors) | Your connected accounts (GitHub, Google, Microsoft): list, connect, grant |
| [`adk contribute`](#adk-contribute) | Volunteer redacted logs/skills/tools/packs (opt-in), or teach ARC |
| [`adk copilot`](#adk-copilot) | OpenCopilot default runtime & multi-agent task-engineering workflow plugins |
| [`adk costs`](#adk-costs) | Show cloud inference costs, savings, and budget |
| [`adk create-app`](#adk-create-app) | Scaffold a standalone sovereign workspace app |
| [`adk creator`](#adk-creator) | Creator account status, Stripe Connect payout onboarding, and earnings |
| [`adk cron`](#adk-cron) | Manage scheduled tasks |
| [`adk crypto`](#adk-crypto) | Crypto payment settings (platform receiving wallet) |
| [`adk decide`](#adk-decide) | Human Decision Cards — raise/list/answer structured asks (automated typed-decision ladder + Brier ledger: use `awdecide`) |
| [`adk deploy`](#adk-deploy) | Deploy AitherOS components or agents |
| [`adk desk`](#adk-desk) | Interact with awdesk bridge: send commands, view history |
| [`adk devices`](#adk-devices) | List, add, inspect and remove the devices enrolled in your workspace |
| [`adk disconnect`](#adk-disconnect) | Disconnect from desktop AitherOS mesh |
| [`adk discover`](#adk-discover) | Find tools, skills, packs and agents for a task (build \| query \| check) |
| [`adk doc`](#adk-doc) | Manage encrypted documents (upload, list, download, delete) |
| [`adk doctor`](#adk-doctor) | Check system health (Python, GPU, LLM backends, API keys) |
| [`adk down`](#adk-down) | Stop the agent + tunnel and remove its autostart |
| [`adk eject`](#adk-eject) | 1-Click Sovereign Off-Ramp: export verifiable weights manifest, scorecards, awzeal unit & offline bundle |
| [`adk embed`](#adk-embed) | Embed text with the tenant platform's embedding engine |
| [`adk enroll`](#adk-enroll) | Register this workstation with the control plane |
| [`adk enterprise`](#adk-enterprise) | Turnkey self-hosted openAW + OccupySaaS installer (init, up, down, doctor, backup) |
| [`adk eval`](#adk-eval) | Evaluate MCP tools and packs on a connected gateway |
| [`adk explore`](#adk-explore) | Browse packs, agents, and skills in the Aitherium marketplace |
| [`adk fairies`](#adk-fairies) | FAIRIES AI/LLM/Inference mesh training & sharded eval scheduler (default AI domain) |
| [`adk family-drive`](#adk-family-drive) | The family drive — keys, files, copy rules, backup and restore |
| [`adk feedback`](#adk-feedback) | Send feedback or logs to your company app's support |
| [`adk fleet`](#adk-fleet) | Create & manage a fleet of agents (local \| managed \| hosted \| cloud-run) |
| [`adk fleet-host`](#adk-fleet-host) | awnix fleet host (WSL2): status, start/stop/restart, reattach data, migrate (dry-run default) |
| [`adk forge`](#adk-forge) | Aither Model Forge (xray\|build\|deploy\|unload\|list\|hotload\|mint) & Agent Forge |
| [`adk free-cloud`](#adk-free-cloud) | Free cloud (your own free-tier keys): run/detect FreeLLMAPI as the non-local route |
| [`adk fusion`](#adk-fusion) | AitherOS Fusion — local-first multi-tier presets, policy, configure, usage & task runs |
| [`adk gateway`](#adk-gateway) | Run agent across messaging platforms |
| [`adk gobbonet`](#adk-gobbonet) | Run GobboNet with keyless web search (clones the UI if needed) |
| [`adk gpu`](#adk-gpu) | the desktop GPU: status \| sleep (= inference dgx) \| wake (= inference on) -- fleet_verbs.py, dry-run default |
| [`adk graph`](#adk-graph) | Provenance graph management (status, drain, claim, ground, context, leaves, lineage, runs, show, purge) |
| [`adk grid`](#adk-grid) | Manage grid distributed nodes (add, remove, list, test, sync) |
| [`adk harness`](#adk-harness) | AitherShell — drive Claude Code, other coding harnesses, agents and real terminals |
| [`adk home`](#adk-home) | Agent Home: host your own agent, pick its model and harness, and let it join games |
| [`adk homelab`](#adk-homelab) | Run a zero-cloud private-LAN Home-Lab Hub (serve, add, list, remove, status) |
| [`adk host`](#adk-host) | Host a self-hosted agent (your model key) + connect it to your fleet — one command |
| [`adk image`](#adk-image) | Generate an image on a local backend (ComfyUI/Sana/SD.Next) |
| [`adk index`](#adk-index) | Index a codebase for code search (CodeGraph) |
| [`adk inference`](#adk-inference) | the inference toggle: on \| dgx \| off \| status (status proves the mode with a real completion per lane) -- fleet_verbs.py, dry-run default |
| [`adk ingest`](#adk-ingest) | Ingest files into the agent's knowledge graph |
| [`adk init`](#adk-init) | Scaffold a new agent project |
| [`adk install`](#adk-install) | Install an agent pack (e.g. adk install pack:openclaw) |
| [`adk instance`](#adk-instance) | Create & manage Aitherium Instances (always-on agent with a stable URL) |
| [`adk integrate`](#adk-integrate) | Connect external tools (GrokBot, Hermes, OpenClaw, etc.) |
| [`adk intel`](#adk-intel) | Contribute open-source intel from feeds you choose (scout, schedule) |
| [`adk invoke`](#adk-invoke) | Invoke a tool on a mesh agent over signed A2A (adk invoke <agent> <skill>) |
| [`adk jobs`](#adk-jobs) | Manage background jobs — LOCAL by default, --remote for the portal/cloud |
| [`adk join`](#adk-join) | One-command community node onboarding (GitHub auth + hardware detection + serve + mesh join + earnings) |
| [`adk kb`](#adk-kb) | Tenant knowledge base on the platform: ingest, query |
| [`adk keys`](#adk-keys) | Manage cloud provider API keys (set, list, test, remove) |
| [`adk kvholder`](#adk-kvholder) | Lend this device's memory to another host's context window (PATN v3 KV holder) |
| [`adk learn`](#adk-learn) | Aither Learn in the terminal: the /learn link, and practice a quest |
| [`adk license`](#adk-license) | Show or sync your license (purchases follow your Aitherium account) |
| [`adk link`](#adk-link) | link this machine to aitherium.com (one sign-in, role-aware bundle) |
| [`adk listen`](#adk-listen) | Real-time audio intelligence — audiobook, meeting, voice notes |
| [`adk local`](#adk-local) |  |
| [`adk login`](#adk-login) | Authenticate with Aitherium (browser device flow) |
| [`adk logout`](#adk-logout) | Clear saved auth tokens |
| [`adk lookout`](#adk-lookout) | Watch Slack, Linear triage or event streams; step in when help is wanted |
| [`adk mail`](#adk-mail) | Sovereign mail: one-command Proton Bridge setup |
| [`adk mcp`](#adk-mcp) | MCP server, IDE setup, and cloud gateway connection |
| [`adk memory`](#adk-memory) | Tenant memory on the platform: remember, recall |
| [`adk mesh`](#adk-mesh) | AitherMesh overlay operations (onboard, list peers) |
| [`adk mobile`](#adk-mobile) | Test Android/iOS apps end to end (Maestro) and keep screenshots as proof |
| [`adk model-forge`](#adk-model-forge) |  |
| [`adk modelforge`](#adk-modelforge) | AitherTrain / ModelForge: list AitherCore presets or launch BF16->PTQ2_A32/Mixed/LoRA/MoLoRA builds |
| [`adk models`](#adk-models) | Browse the model catalogue, check hardware fit, inspect metadata, pull verified cartridges, setup aitherkvcache, serve and benchmark them (list \| fit \| recommend \| info \| setup \| pull \| use \| bench) |
| [`adk mothership`](#adk-mothership) |  |
| [`adk new`](#adk-new) | Scaffold a full template app (e.g. deep-research, flue) |
| [`adk notebook`](#adk-notebook) | Plan, run, and inspect Agent Notebooks (.anb) on Genesis |
| [`adk onboard`](#adk-onboard) | Interactive onboarding — detect, configure, integrate |
| [`adk onboard-remote`](#adk-onboard-remote) | Add a computer you can SSH into to your devices (install, pair, verify online) |
| [`adk operator`](#adk-operator) | Ask your workspace's Aither Operator (same policy and audit as Aither Control) |
| [`adk pack`](#adk-pack) | Manage ToolPack extensions (list, search, install, enable, remove, info) |
| [`adk packs`](#adk-packs) | List available agent packs |
| [`adk pair`](#adk-pair) | Pair this machine with the portal as an inference node (6-char code from the portal) |
| [`adk pair-mode`](#adk-pair-mode) | Let a device that is already yours find this one on the Wi-Fi (5 minutes) |
| [`adk patterns`](#adk-patterns) | Prompt patterns: list, show, run, import |
| [`adk platform`](#adk-platform) | Internal platform toolkit (merged from aither-platform) |
| [`adk pool`](#adk-pool) | Pool spare phones and PCs into one local AI endpoint (worker / hub / status / plan) |
| [`adk publish`](#adk-publish) | Publish agent to the Aitherium marketplace |
| [`adk publish-preflight`](#adk-publish-preflight) | Check a package can actually be published: an interpreter that meets requires-python, and a wheel that installs AND imports |
| [`adk quickstart`](#adk-quickstart) | Sign in, enrol this device (--local: local GPU setup, --cloud: BYOK provider keys) |
| [`adk quickstart-local`](#adk-quickstart-local) | Local inference quickstart (no cloud required) |
| [`adk quota`](#adk-quota) | Show unified AitherOS quota, token, and Fusion usage summary |
| [`adk rc`](#adk-rc) | Remote control: enrol this machine and hold the link so its sessions are reachable from your phone (supports status, off, --name) |
| [`adk register`](#adk-register) | Create a new Aitherium account |
| [`adk relay`](#adk-relay) | Connect this agent to AitherRelay chat (join + serve DMs) |
| [`adk reregister`](#adk-reregister) | Re-register endpoint(s) with A2A public keys (backfill for existing endpoints) |
| [`adk router`](#adk-router) |  |
| [`adk routing`](#adk-routing) | Manage per-intent model routing (which model handles which task) |
| [`adk run`](#adk-run) | Start the agent server |
| [`adk sandbox`](#adk-sandbox) | Self-host AitherSandbox + link it to your portal (optional safe-testing) |
| [`adk secret`](#adk-secret) | Manage secrets (list, get, set, pull, push, sync) |
| [`adk setup`](#adk-setup) | Interactive GPU setup wizard (vLLM/llama.cpp) + optional AitherOS stack |
| [`adk setup-all`](#adk-setup-all) | Install/set up all AitherOS client products (adk + shell + node + connect) |
| [`adk shell`](#adk-shell) | Launch AitherShell interactive terminal |
| [`adk skills`](#adk-skills) | Skills: learned (saved prompts) and installable (awskills) |
| [`adk solve`](#adk-solve) | Run the reasoning loop on an environment (toy, debug, system, or ARC-AGI-3) |
| [`adk soul`](#adk-soul) | Import/export SOUL.md identity files |
| [`adk spec`](#adk-spec) | Spec-driven change workflow: proposal -> delta specs -> tasks -> archive |
| [`adk spend`](#adk-spend) | Cloud LLM spend: totals, per provider/model, top callers, DeepSeek balance |
| [`adk ssh`](#adk-ssh) | Open a remote terminal into a prod/dev environment via the tunnel |
| [`adk ssh-cert`](#adk-ssh-cert) | Fetch a short-lived SSH certificate from the AitherCert SSH CA (GitHub org SSH) |
| [`adk stack`](#adk-stack) | Sync, check, and bring up the full local AitherOS stack (up\|sync\|status) or supervise Room+llama.cpp |
| [`adk start`](#adk-start) | Start chatting with your codebase (zero config) |
| [`adk status`](#adk-status) | Show backend and service status |
| [`adk storage`](#adk-storage) | Storage inventory — scan a drive, rank what fills it, diff, propose, apply |
| [`adk support`](#adk-support) | Get help — Discord, GitHub, docs |
| [`adk sync`](#adk-sync) | Sync local directory with AitherOS platform |
| [`adk teleport`](#adk-teleport) | Bidirectional sovereign agent migration (pack, inspect, unpack, push, pull) |
| [`adk tenant`](#adk-tenant) | Company app helpers (watch an Inbox folder) |
| [`adk test`](#adk-test) | Run agent tests |
| [`adk tier`](#adk-tier) | Manage sovereign 4-tier OS posture (homeos \| aitheros \| upriseos \| fairies) |
| [`adk tools`](#adk-tools) | Manage available tools (list, sync from platform) |
| [`adk train`](#adk-train) | Manage model training (launch, monitor, cancel) |
| [`adk tui`](#adk-tui) | Launch the Aither interactive TUI (awsh-tui), installing via uv on first run |
| [`adk ui`](#adk-ui) | Manage the agent's web UI pack (ls / set / path) |
| [`adk uninstall`](#adk-uninstall) | Remove local ~/.aither cache/models/settings and print package & shell cleanup steps |
| [`adk up`](#adk-up) | Boot the default aw* brick stack + awsh shell (or --fleet-agent for cloud tunnel) |
| [`adk upgrade`](#adk-upgrade) | Open upgrade/checkout page for a pack or plan |
| [`adk vault`](#adk-vault) | Lockbox for the live secrets vault (setup, ls, get, search, rotate, lock) |
| [`adk voice`](#adk-voice) | Voice services (serve standalone HTTP server) |
| [`adk volunteer`](#adk-volunteer) | Volunteer embedding compute for DGG (enroll, serve, start) |
| [`adk wallet`](#adk-wallet) | Your Aitherium wallet: balance, bought/earned/spent, how to buy |
| [`adk whoami`](#adk-whoami) | Show current auth status, config and entitlement tier |
| [`adk wizard`](#adk-wizard) | First-run wizard — hardware detection, setup recommendations, auth token |
| [`adk wm`](#adk-wm) | World model management (status, inspect, train, reset, dream) |
| [`adk workflow`](#adk-workflow) | Claude Code Workflow runs mirrored as expeditions |
| [`adk workspace`](#adk-workspace) | Manage dev workspaces on AitherOS tunnel |
| [`adk x-session`](#adk-x-session) | Bootstrap the autonomous X poster's logged-in session |
| [`adk zeals`](#adk-zeals) |  |

---

## `adk acp`

Agent Client Protocol: serve an agent to ACP editors, or drive an external ACP agent

**Subcommands**

- `adk acp serve` — Serve an AitherOS agent over ACP stdio (the editor-facing entrypoint)
- `adk acp login` — Interactive AitherIdentity sign-in (ACP Terminal Auth entrypoint)
- `adk acp connect` — Connect to an external ACP agent and report its identity
- `adk acp prompt` — Prompt an external ACP agent once and print its reply
- `adk acp list-sessions` — List sessions of an external ACP agent
- `adk acp config` — Emit editor config that runs `adk acp serve` as an ACP agent

## `adk addon`

Manage self-hosted addons / components (Qdrant, RAG, awgym, awdesk, ...)

**Subcommands**

- `adk addon list` — Show available addons + status
- `adk addon enable` — Pull image, start container, register with portal
- `adk addon disable` — Stop container, deregister
- `adk addon status` — Health + metrics for addons
- `adk addon logs` — Tail container logs
- `adk addon update` — Pull latest images for all enabled addons

## `adk admin`

Platform administration & ADAC script generator (directory, appliances, workflows, invites)

**Subcommands**

- `adk admin create-token` — Create a node token on the desktop for mesh enrollment
- `adk admin recipes` — List or render Windows ADAC-style platform scripts (adk, PowerShell, curl, awflow)
- `adk admin directory` — Enterprise Directory (LDAP/DIT) queries, user/role/tenant lookups, and sync
- `adk admin appliances` — Sovereign awnix Appliance twins: list, provision, or dispatch a managed turn
- `adk admin workflows` — Genesis workflows & multi-seat awflow governance audits
- `adk admin invites` — List or mint role-scoped workspace collaborator invites on Genesis

## `adk aeon`

Multi-agent group chat

| option | type | required | default | description |
|---|---|---|---|---|
| `-p`, `--preset` | str |  |  | Preset: balanced, creative, technical, security, minimal, duo_code, research |
| `-a`, `--agents` | str |  |  | Comma-separated agent names (e.g. demiurge,athena) |
| `-r`, `--rounds` | int |  | `1` | Discussion rounds per message (default: 1) |
| `--no-synthesize` | str |  | `false` | Skip orchestrator synthesis |

## `adk agent`

Run/manage host-tier agent loops (run, list, status, stop)

**Subcommands**

- `adk agent run` — Start a host-tier agent loop
- `adk agent list` — List running agent loops
- `adk agent status` — Show status of an agent loop
- `adk agent stop` — Stop a running agent loop
- `adk agent bind` — Apply a pack (listing or license) to your agent binding
- `adk agent swap-brain` — Swap the agent's brain pack
- `adk agent backend` — Set the agent's backend (local \| managed \| ...)
- `adk agent managed` — Managed (hosted twin) agent: status\|chat\|run\|resync\|byok
- `adk agent twin` — Deploy this project's agent as a self-hosted twin: deploy\|list

## `adk agent-prompt`

Print the setup prompt for AI coding agents

| option | type | required | default | description |
|---|---|---|---|---|
| `--raw` | str |  | `false` | Print raw prompt without footer |
| `--start` | str |  | `false` | Print the short one-prompt on-ramp instead: paste it into a coding agent and it ends with a running agent that called a gateway tool |

## `adk agents`

Discover agents in the mesh (ls)

**Subcommands**

- `adk agents ls` — List every agent in the mesh + its inference backend

## `adk aither-router`

**Subcommands**

- `adk aither-router up` — Start the local multi-model HTTP router
- `adk aither-router connect` — Point a coding agent (claude/codex/cursor/aider/cline/opencode/all) at adk router
- `adk aither-router status` — Show discovered backends, lane winners, and connected clients
- `adk aither-router calibrate` — Calibrate discovered backends for MCTS capability routing

## `adk aitherbench`

AitherBench SaaS: run 14-dim hard-oracle + batch=1 silicon benchmarks and fetch signed scorecards

**Subcommands**

- `adk aitherbench suites` — List available AitherBench suites and Hosted Credits pricing
- `adk aitherbench run` — Run AitherBench against an OpenAI-compatible model endpoint
- `adk aitherbench scorecard` — Fetch signed JSON + Markdown scorecard for a run ID
- `adk aitherbench compare` — Compare 2+ AitherBench runs head-to-head

## `adk aithercore`

Auto-setup & run AitherCore (3B/8B/14B) locally via Docker/Podman and drive it with awsh

**Subcommands**

- `adk aithercore up` — Pull ghcr.io/aitherium/aithercore, auto-pick 3B/8B/14B by VRAM, verify & wire awsh
- `adk aithercore status` — Show local AitherCore container & /health status
- `adk aithercore down` — Stop and remove the managed local AitherCore container
- `adk aithercore chat` — Ensure local AitherCore is up and launch `awsh` wired to it
- `adk aithercore cartridge` — List, resolve, or mount signed FP16 AitherCore LoRA cartridges
- `adk aithercore pull` — Pull, verify (SHA-256 + awseal Ed25519), and register a tenant LoRA cartridge

## `adk ambient`

Make the agent an expert on what you're doing in this terminal

**Subcommands**

- `adk ambient install` — Add the shell hook to your profile (opt-in)
- `adk ambient uninstall` — Remove the shell hook
- `adk ambient report` — Report one finished command (called by the shell hook)
- `adk ambient brief` — What does the agent already know about this?
- `adk ambient status` — Show ambient loop stats and engine health

## `adk antigravity`

Install and audit the Google Antigravity AitherOS integration (setup/doctor)

**Subcommands**

- `adk antigravity setup` — Install the AitherOS Antigravity plugin (MCP, hooks, rules, skills)
- `adk antigravity doctor` — Audit the Antigravity AitherOS plugin and hook bridge
- `adk antigravity handoff` — Export a Markdown handoff brief from a local or mesh-peer Antigravity session
- `adk antigravity local` — Configure & run the local multi-protocol bridge (Gemini v1beta + Anthropic + OpenAI) for agy/SDK/awsh/awharness
- `adk antigravity triage` — Triage, retitle, and auto-archive clean automated Antigravity sessions via ConversationService

## `adk approvals`

List/approve/deny A2A permission cards blocking federated agents

**Subcommands**

- `adk approvals list` — Show pending permission cards
- `adk approvals approve` — Approve a card and mint its one-time grant token
- `adk approvals deny` — Refuse a card; no token is minted

| option | type | required | default | description |
|---|---|---|---|---|
| `--url` | str |  |  | A2A gateway base URL (default $AITHER_A2A_URL or https://127.0.0.1:8766) |
| `--json` | str |  | `false` | Emit raw JSON |

## `adk auth`

Approve device logins and authenticate external OAuth providers

**Subcommands**

- `adk auth approve` — Approve a pending device-login code (XXXX-XXXX or URL) from this already-signed-in machine
- `adk auth google-ai-plan` — Sign in with Google AI Plan (Desktop PKCE + RFC 9449 DPoP)

## `adk autoupdate`

opt in/out of daemons restarting onto validated new code (status|on|off|apply)

| option | type | required | default | description |
|---|---|---|---|---|
| `<autoupdate_args>` | str |  |  | status \| on \| off \| apply |

## `adk awconnect`

Install / check the Awconnect browser extension

**Subcommands**

- `adk awconnect install` — Stage the extension, open the browser's extensions page, copy the folder path, and watch for the load
- `adk awconnect status` — Is Awconnect loaded, enabled and current in any browser?
- `adk awconnect path` — Print the folder to Load unpacked
- `adk awconnect pair` — Pair the Awconnect extension with this machine's daemon: approve a code it shows, list pending requests, or revoke every paired token
- `adk awconnect native-host` — Run the Chromium Native Messaging host stdio bridge (or --install-manifest)
- `adk awconnect handoff-url` — Upgrade an aitherium.com URL via local daemon SSO handoff (fail-soft)
- `adk awconnect scan` — find and identify every box on the LAN (mDNS + ARP + port/health probe + AitherMesh join)
- `adk awconnect beacon` — advertise this box as _aither._tcp (Avahi) so a DHCP change never loses it: status\|render\|enable\|disable

## `adk awrouter`

Zero-Docker local multi-model router (awrouter; aliases: router, aither-router)

**Subcommands**

- `adk awrouter up` — Start the local multi-model HTTP router
- `adk awrouter connect` — Point a coding agent (claude/codex/cursor/aider/cline/opencode/all) at adk router
- `adk awrouter status` — Show discovered backends, lane winners, and connected clients
- `adk awrouter calibrate` — Calibrate discovered backends for MCTS capability routing

## `adk awzeal`

Local awzeal inference, LoRA hotload & agent launcher (start|status|models|lora)

**Subcommands**

- `adk awzeal start` — Auto-detect hardware tier, discover/pull GGUF + mmproj + MTP, and serve OpenAI + Anthropic HTTP
- `adk awzeal status` — Instant hardware tier, active model, VRAM/tok-s, and local model count
- `adk awzeal stop` — Stop the managed awzeal front-door and engine processes
- `adk awzeal models` — List discovered local GGUF + mmproj models and Aitherium HF catalog
- `adk awzeal pull` — One-click pull of verified Aitherium GGUF + mmproj + MTP weights
- `adk awzeal launch` — Launch a coding agent wired to local awzeal with safe context-window headroom
- `adk awzeal lora` — Hot-swap LoRA adapters on local/mesh awzeal engine (list \| load \| unload)

## `adk backend`

Manage LLM backends (list, set, test, switch, status)

**Subcommands**

- `adk backend list` — Show detected and configured backends
- `adk backend guide` — Step-by-step setup guide for a backend (no arg = menu)
- `adk backend set` — Set default backend
- `adk backend add` — Register a custom backend (acp: drive an external ACP agent)
- `adk backend set-reasoning` — Set reasoning-only backend (effort 7+)
- `adk backend test` — Test current backend with a simple prompt
- `adk backend switch` — Switch to a different inference backend
- `adk backend use` — Switch the RUNNING agent live to a preset (no restart)
- `adk backend status` — Show current backend configuration and connectivity

## `adk backup`

Backup all agent data (memory, graphs, config)

| option | type | required | default | description |
|---|---|---|---|---|
| `-o`, `--output` | str |  |  | Output file path (default: aither-backup-<timestamp>.tar.gz) |

## `adk balance`

Your Aitherium wallet: balance, bought/earned/spent, how to buy

| option | type | required | default | description |
|---|---|---|---|---|
| `--ledger` | int |  | `0` | Also show the last N ledger rows |
| `--json` | str |  | `false` | Machine-readable output |
| `--gateway` | str |  |  | Gateway URL (default api.aitherium.com) |

## `adk baseline`

Report the ready-to-code component baseline (--json, --sync)

| option | type | required | default | description |
|---|---|---|---|---|
| `--json` | str |  | `false` | Emit rows as JSON |
| `--sync` | str |  | `false` | Compare installed components with ~/.aither/baseline.json (0 match, 1 drift, 2 no record) |

## `adk bench`

Empirical model benchmarking and capability-profile calibration

**Subcommands**

- `adk bench calibrate` — Ingest benchmark JSONs or run aitherbench to build capability_profiles.json

## `adk bench-saas`

**Subcommands**

- `adk bench-saas suites` — List available AitherBench suites and Hosted Credits pricing
- `adk bench-saas run` — Run AitherBench against an OpenAI-compatible model endpoint
- `adk bench-saas scorecard` — Fetch signed JSON + Markdown scorecard for a run ID
- `adk bench-saas compare` — Compare 2+ AitherBench runs head-to-head

## `adk bonsai`

Small on-device Bonsai model (llama.cpp, CPU; phone-friendly)

**Subcommands**

- `adk bonsai setup` — Install llama.cpp + a Bonsai 1 Q1_0 model and start it
- `adk bonsai status` — Is the local Bonsai server answering?

## `adk bonsai-local`

Run a Bonsai model on your own computer (:8090), natively — any size, GPU or CPU, no container needed

| option | type | required | default | description |
|---|---|---|---|---|
| `--port` | int |  | `8090` | Port to serve on, loopback only (default: 8090) |
| `--model` | str |  |  | bonsai-1.7b \| bonsai-4b \| bonsai-8b \| bonsai-27b (Bonsai 1, Q1_0) \| bonsai2-27b (PQ2_0 on CUDA/Metal, PTQ1_0 on CPU/Vulkan). Omitted = --auto. ling-tiny-8b: --container only |
| `--auto` | str |  | `false` | Pick the largest size that fits this computer's GPU memory (or RAM when nothing fits the GPU); the default |
| `--backend` | str |  |  | Force the llama.cpp build instead of detecting it |
| `--quant` | str |  |  | Force the weight file (Bonsai 2: PQ2_0 or PTQ1_0) |
| `--status` | str |  | `false` | What fits here, what is installed and whether it answers |
| `--json` | str |  | `false` | Machine-readable output (the Desk app reads this) |
| `--remove` | str |  | `false` | Stop the local model and remove its autostart |
| `--purge` | str |  | `false` | With --remove: also delete the downloaded weights and server |
| `--no-autostart` | str |  | `false` | Start it now only; do not start it at sign-in |
| `--no-smoke` | str |  | `false` | Skip the chat + tool-call check after it starts |
| `--no-configure` | str |  | `false` | Do not make bonsai-local your default adk backend |
| `--container` | str |  | `false` | Run the Docker image instead (bonsai2-27b, bonsai-27b or ling-tiny-8b); the pre-native path |
| `--dry-run` | str |  | `false` | Show what would run without starting anything |
| `--stop` | str |  | `false` | Stop the local model (with --container: remove the container) |

## `adk bot`

Scaffold, validate, dev-serve, chat, verify (awseal.json), and deploy (awzeal/zero-libc, awrun confinement) Gemini/OpenAI bots

**Subcommands**

- `adk bot new` — Scaffold a new Gemini-style or OpenAI-style bot (supports awzeal/zero-libc)
- `adk bot validate` — Static zero-execution BOT001-BOT008 validation
- `adk bot dev` — Serve the bot locally with Playground UI
- `adk bot chat` — Send a single prompt to a bot directory
- `adk bot verify` — Verify an awseal.json signed bot bundle (fail-closed)
- `adk bot deploy` — Package or deploy a bot (local\|discord\|fleet\|awrun confinement & awseal.json)

## `adk brain`

Compile and inspect Tenant Company Brain cartridges (Genesis :8001 or --local)

**Subcommands**

- `adk brain compile` — Compile a tenant Company Brain cartridge bundle
- `adk brain status` — Inspect Company Brain bases and compiled bundles

## `adk bricks`

Aither World bricks and the awnix OS — list, outdated, upgrade (tested, auto-rollback), rollback

| option | type | required | default | description |
|---|---|---|---|---|
| `<bricks_args>` | str |  |  | list \| outdated \| upgrade \| test \| rollback \| os \| history |

## `adk briefs`

List and read executive briefs

**Subcommands**

- `adk briefs list` — List recorded briefs
- `adk briefs show` — Print one brief in full

## `adk business`

Aither Business Desk — non-technical business flavor, AitherOne, AitherCore local models, .WORKFORCE twins & Claude migration

**Subcommands**

- `adk business status` — Show active Business Desk posture, AitherCore model, .WORKFORCE twins, and workspace links
- `adk business init` — Configure Aither Business Desk flavor (self-hosted first)
- `adk business models` — Detect hardware and recommend the right AitherCore / AitherZeal / AitherApex local model
- `adk business twins` — Generate a .WORKFORCE Managed Agent Twin deployment plan for your platform of choice
- `adk business migrate-claude` — Import Claude / Anthropic exports, projects, CLAUDE.md, and MCP configs locally (0 bytes uploaded)
- `adk business workspaces` — Show openaw.org, AitherOne, Veil, and AitherDesk workspace links

## `adk byok`

Unified BYOK frontier key vault, masked status, and awsh/byok-starter sync

**Subcommands**

- `adk byok status` — Show BYOK provider status, vault permissions (0600), and byok-starter readiness
- `adk byok set` — Store a provider key in ~/.aither/provider_keys.json (0600) via file or stdin
- `adk byok sync` — Sync masked BYOK vault metadata to awsh config and validate byok-starter preset

## `adk catalog`

Browse and install catalog entries: packs, agents, bundles (list | get | install)

| option | type | required | default | description |
|---|---|---|---|---|
| `<catalog_args>` | str |  |  | list \| get ID \| install ID |

## `adk chat`

Chat with a mesh agent by name (adk chat <agent> [msg])

| option | type | required | default | description |
|---|---|---|---|---|
| `<agent>` | str | yes |  | Agent name from `adk agents ls` |
| `<message>` | str |  |  | Message (omit for an interactive loop) |
| `--refresh` | str |  | `false` | Force cloud mesh refresh instead of local agents.json fast-path |

## `adk claude`

Run scoped headless Claude Code subagents (serve/spawn/runs/kill)

**Subcommands**

- `adk claude serve` — Run the subagent runner daemon
- `adk claude spawn` — Spawn a scoped subagent run
- `adk claude runs` — List subagent runs
- `adk claude kill` — Cancel a run
- `adk claude setup` — Install the awsh plugin + apply the awsettings preset
- `adk claude doctor` — Audit Claude Code settings/hooks/MCP (CCD001-006)
- `adk claude hookd` — Run hooks in-process, no spawn per hook: serve\|ensure\|health\|convert\|revert

## `adk claude-account`

Manage multiple Claude Code (Anthropic) account profiles

**Subcommands**

- `adk claude-account save` — Save current Claude Code login
- `adk claude-account list` — List saved profiles
- `adk claude-account switch` — Switch to a saved profile
- `adk claude-account current` — Show current profile name
- `adk claude-account remove` — Delete a saved profile
- `adk claude-account usage` — Show multi-account usage and scheduling status

## `adk claude-model`

Switch Claude Code between DeepSeek, Kimi, local AitherOS models, and Anthropic

**Subcommands**

- `adk claude-model list` — Show available model profiles
- `adk claude-model use` — Switch Claude Code to a profile
- `adk claude-model status` — Show the active profile
- `adk claude-model restore` — Flip back to the previously saved profile
- `adk claude-model check` — Prove the active profile answers a real turn
- `adk claude-model bridge` — Manage the translation bridge
- `adk claude-model auto` — One-shot: start bridge + switch + verify
- `adk claude-model failover` — Test current; if broken, switch to next working provider
- `adk claude-model watch` — NOT IMPLEMENTED — use `adk claude-model failover`
- `adk claude-model plan` — → Anthropic Opus 5 (architecture, design, review)
- `adk claude-model code` — → DeepSeek Flash (fast ultracode, 1M context)
- `adk claude-model reason` — → DeepSeek Pro (deep reasoning, 1M context)
- `adk claude-model kimi` — → Kimi K3 (1M context, thinking always on)
- `adk claude-model local` — → qwen3.6-27b on DGX
- `adk claude-model fast` — → gemma4-12b for trivial tasks

## `adk component`

**Subcommands**

- `adk component list` — Show available addons + status
- `adk component enable` — Pull image, start container, register with portal
- `adk component disable` — Stop container, deregister
- `adk component status` — Health + metrics for addons
- `adk component logs` — Tail container logs
- `adk component update` — Pull latest images for all enabled addons

## `adk components`

**Subcommands**

- `adk components list` — Show available addons + status
- `adk components enable` — Pull image, start container, register with portal
- `adk components disable` — Stop container, deregister
- `adk components status` — Health + metrics for addons
- `adk components logs` — Tail container logs
- `adk components update` — Pull latest images for all enabled addons

## `adk connect`

Connect a workspace or coding harness via routed MCP, or join mesh

| option | type | required | default | description |
|---|---|---|---|---|
| `<workspace>` | str |  |  | Workspace slug (e.g. openaw, w/my-team) to connect via scoped routed MCP |
| `--stack` | str |  | `false` | Wire the full local Aither Stack (awdk + awsh + awnode + awdaemons) |
| `--awdk` | str |  | `false` | Wire awdk (Aither Dev Kit :8099) to this workspace |
| `--awsh` | str |  | `false` | Wire awsh (Aither Shell :8362) to this workspace |
| `--awnode` | str |  | `false` | Wire awnode (AitherMesh / router :8150 / awzeal :8126) to this workspace |
| `--awdaemons` | str |  | `false` | Wire sovereign fleet daemons (awdesk, gateway, worldmodel, microsec) |
| `--antigravity` | str |  | `false` | Wire Google Antigravity (~/.gemini/antigravity/mcp_config.json) |
| `--claude` | str |  | `false` | Wire Claude Code (~/.claude.json) |
| `--codex` | str |  | `false` | Wire OpenAI Codex (~/.codex/config.toml) |
| `--cursor` | str |  | `false` | Wire Cursor (~/.cursor/mcp.json) |
| `--windsurf` | str |  | `false` | Wire Windsurf (~/.codeium/windsurf/mcp_config.json) |
| `--hermes` | str |  | `false` | Wire Hermes Agent (~/.hermes/config.yaml) |
| `--all` | str |  | `false` | Wire all detected coding harnesses |
| `--local-mcp` | str |  |  | Ingest a local mcp.json file into ~/.aither/connected_mcps.json (0600, awrun+awwall confined) |
| `--gateway-url` | str |  |  | Override MCP gateway origin (default: https://mcp.aitherium.com) |
| `--dry-run` | str |  | `false` | Preview config changes without writing |
| `--verify` | str |  | `false` | Run live aither_status gateway verification |
| `--json` | str |  | `false` | Print machine-readable JSON result |
| `--home` | str |  |  | Override home directory for config discovery |
| `--api-key` | str |  |  | AITHER_API_KEY for cloud inference |
| `--elysium` | str |  |  | Connect to desktop AitherOS (e.g. http://192.168.1.10:8001) |
| `--token` | str |  |  | Node token for desktop mesh authentication |
| `--save` | str |  | `true` | Save config to ~/.aither/config.json (default: true) |
| `--no-save` | str |  | `true` | Don't save config |

## `adk connectors`

Your connected accounts (GitHub, Google, Microsoft): list, connect, grant

**Subcommands**

- `adk connectors list` — Every connector and whether it is connected
- `adk connectors status` — One connector (exit 1 when not connected)
- `adk connectors connect` — Open the Connections window on a connector
- `adk connectors grant` — Let an agent use a connector (read, write or git)

## `adk contribute`

Volunteer redacted logs/skills/tools/packs (opt-in), or teach ARC

**Subcommands**

- `adk contribute on` — Opt in (all categories, or the ones named)
- `adk contribute off` — Opt out (all categories, or the ones named)
- `adk contribute preview` — Show the exact redacted payload an upload would send
- `adk contribute delete` — Opt out of everything and request removal of what was sent
- `adk contribute upload` — Send consented, redacted items now
- `adk contribute register` — Mint a free wallet + contributor token (idempotent)
- `adk contribute play` — Play ARC games and stream every transition (needs: pip install 'awdk[arc]')
- `adk contribute status` — Your consent per category, then ARC accepted count + quota
- `adk contribute leaderboard` — Who has taught it the most
- `adk contribute solo` — Print the one-command self-host (train YOUR own model)

## `adk copilot`

OpenCopilot default runtime & multi-agent task-engineering workflow plugins

**Subcommands**

- `adk copilot status` — Show active OpenCopilot runtime, model, Fusion route, and workflow
- `adk copilot workflows` — List available & installed workflow plugins
- `adk copilot list`
- `adk copilot ls`
- `adk copilot use` — Activate a Copilot workflow plugin (e.g. coding, deep-research)
- `adk copilot install` — Install a workflow plugin from catalog ID or manifest file

| option | type | required | default | description |
|---|---|---|---|---|
| `--json` | str |  | `false` | Machine-readable JSON output |
| `--aither-home` | str |  |  | Override ~/.aither home directory |

## `adk costs`

Show cloud inference costs, savings, and budget

**Subcommands**

- `adk costs summary` — Show cost summary (default)
- `adk costs compare` — Compare AitherOS vs raw API costs
- `adk costs budget` — Set monthly spending budget

| option | type | required | default | description |
|---|---|---|---|---|
| `--period` | str |  | `day` | Time period |

## `adk create-app`

Scaffold a standalone sovereign workspace app

| option | type | required | default | description |
|---|---|---|---|---|
| `<name>` | str | yes |  | App name (e.g. 'ACME Assistant') |
| `-o`, `--output` | str |  |  | Output directory (default: ./<slug>) |
| `--company` | str |  |  | Company name |
| `--industry` | str |  | `general` | Industry vertical |
| `--description` | str |  |  | What this app does |
| `--subdomain` | str |  |  | URL slug (auto-derived from name) |
| `--color` | str |  | `#6366f1` | Primary brand color |
| `--port` | int |  |  | Application port (default: auto 8900-8999) |
| `--template` | str |  | `sovereign` | Base template (default: sovereign) |
| `--llm-provider` | str |  | `aitheros` | LLM provider (default: aitheros) |
| `--force` | str |  | `false` | Overwrite existing directory |
| `--dry-run` | str |  | `false` | Show planned files without writing anything |

## `adk creator`

Creator account status, Stripe Connect payout onboarding, and earnings

**Subcommands**

- `adk creator status` — Show publisher approval status and Stripe Connect payout readiness
- `adk creator onboard` — Start or resume Stripe Connect Express payout onboarding
- `adk creator earnings` — Show creator sales, 80%% revenue share, and payout history

## `adk cron`

Manage scheduled tasks

**Subcommands**

- `adk cron list` — List scheduled jobs
- `adk cron add` — Add a cron job
- `adk cron remove` — Remove a cron job

## `adk crypto`

Crypto payment settings (platform receiving wallet)

**Subcommands**

- `adk crypto platform-get` — Show the receiving wallet, facilitator, network
- `adk crypto platform-set` — Set them in the vault (platform admin)

| option | type | required | default | description |
|---|---|---|---|---|
| `--gateway` | str |  |  | MCP gateway URL |
| `--json` | str |  | `false` | print the raw answer |

## `adk decide`

Human Decision Cards — raise/list/answer structured asks (automated typed-decision ladder + Brier ledger: use `awdecide`)

| option | type | required | default | description |
|---|---|---|---|---|
| `<decide_args>` | str |  |  | ask \| list \| show \| answer \| cancel \| watch \| sweep |

## `adk deploy`

Deploy AitherOS components or agents

**Subcommands**

- `adk deploy vllm` — Deploy vLLM containers directly (use 'adk setup' for guided wizard)
- `adk deploy node` — Deploy agent node (default: ADK-native lightweight; --genesis for full stack)
- `adk deploy core` — Core services (Node, Pulse, Watch, Genesis, Veil)
- `adk deploy full` — Full AitherOS stack (~31 containers)
- `adk deploy fleet-refresh` — Rebuild all lib-baking Python images + safe rolling recreate of the running fleet
- `adk deploy addons` — Deploy self-hosted addon services
- `adk deploy connect` — Awconnect browser extension
- `adk deploy desktop` — Install or update the Aither app (latest verified release, as the setup page)
- `adk deploy grid` — Deploy grid distributed stack (GPU + Mac + cluster)
- `adk deploy stop` — Stop a running deployment
- `adk deploy agent` — Deploy a local agent container or tenant agent

## `adk desk`

Interact with awdesk bridge: send commands, view history

**Subcommands**

- `adk desk command` — Send a command to the desktop
- `adk desk history` — Show recent commands and replies
- `adk desk fleet` — Machine fleet via the desk bridge: status \| down \| up \| gaming \| resume \| adopt \| panel
- `adk desk desktop` — Desktop surfaces via awdesk: overlay \| app \| status
- `adk desk commands` — List the desk's commands (palette rows)
- `adk desk run` — Run one desk command by id (see `adk desk commands`)
- `adk desk gate` — Permissioned remote desktop access gate (on \| off \| status, Decision Card enforced)

## `adk devices`

List, add, inspect and remove the devices enrolled in your workspace

**Subcommands**

- `adk devices list` — List enrolled devices
- `adk devices add` — Add a device: mint a pairing code, show it with a QR, wait for it (or --adb for zero-touch Android)
- `adk devices status` — Show one device (default: this one)
- `adk devices rename` — Name a device (shown instead of its hostname; "" clears)
- `adk devices rm` — Remove a device from the workspace
- `adk devices command` — Send a device one signed, audited command (the Control channel)
- `adk devices command-log` — The commands sent to a device and what each reported

## `adk disconnect`

Disconnect from desktop AitherOS mesh

## `adk discover`

Find tools, skills, packs and agents for a task (build | query | check)

| option | type | required | default | description |
|---|---|---|---|---|
| `<discover_args>` | str |  |  | build \| query "<task>" \| check \| --self-test |

## `adk doc`

Manage encrypted documents (upload, list, download, delete)

**Subcommands**

- `adk doc upload` — Upload and encrypt a document
- `adk doc list` — List your encrypted documents
- `adk doc get` — Download and decrypt a document
- `adk doc delete` — Delete a document

## `adk doctor`

Check system health (Python, GPU, LLM backends, API keys)

| option | type | required | default | description |
|---|---|---|---|---|
| `--all` | str |  | `false` | Show every failing check and each check's full output |

## `adk down`

Stop the agent + tunnel and remove its autostart

| option | type | required | default | description |
|---|---|---|---|---|
| `--keep-autostart` | str |  | `false` | Stop now but leave the reboot-autostart entry in place |

## `adk eject`

1-Click Sovereign Off-Ramp: export verifiable weights manifest, scorecards, awzeal unit & offline bundle

| option | type | required | default | description |
|---|---|---|---|---|
| `--tenant` | str | yes |  | Workspace / tenant slug |
| `--preset` | str |  | `aithercore-14b-ptq2` |  |
| `--lora` | str |  |  | Optional FP16 LoRA cartridge filename |
| `--bench-runs` | str |  |  | Comma-separated AitherBench run IDs to embed |
| `--profile` | str |  | `chat-minimal` |  |
| `--manifest-only` | str |  | `false` | Print signed manifest JSON without tarball download |
| `--out` | str |  |  | Output .tar.gz path |
| `--url` | str |  |  | Genesis base URL |
| `--token` | str |  |  |  |

## `adk embed`

Embed text with the tenant platform's embedding engine

| option | type | required | default | description |
|---|---|---|---|---|
| `<text>` | str | yes |  | Text to embed |
| `--dim` | int |  | `768` | MRL dimension (64-3072, default 768) |
| `--modality` | str |  | `text` |  |
| `--json` | str |  | `false` | Print the full JSON response |

## `adk enroll`

Register this workstation with the control plane

| option | type | required | default | description |
|---|---|---|---|---|
| `--portal` | str |  |  | Portal URL (default: api.aitherium.com) |
| `--genesis` | str |  |  | Genesis URL (default: localhost:8001) |
| `--no-heartbeat` | str |  | `false` | Skip background heartbeat |
| `--force` | str |  | `false` | Re-enroll even if already registered |
| `--invite` | str |  |  | Onboarding invite code (ABCDE-23456) or link token: join the organisation's device mesh with the invited role and enroll this device under it before registering the node |
| `--yes` | str |  | `false` | With --invite: skip the confirmation that names the organisation (unattended runs) |
| `--label` | str |  |  | Name for this device under --invite (default: hostname) |
| `--inference-url` | str |  | `auto` | Local inference base URL to advertise (e.g. http://127.0.0.1:8080). 'auto' probes $BONSAI_PORT/8080, 8099 (llama-server), 8090 (awnode), 8120 (vLLM) in that order |
| `--node-class` | str |  |  | What this device is (default: detected from the hardware) |
| `--no-autostart` | str |  | `false` | Do not install the per-user heartbeat autostart (python -m adk.node_beat); the machine then reads offline once this command exits |
| `--no-link` | str |  | `false` | Do not hold the outbound reverse link to the tunnel. WireGuard stays the default where `wg` exists; without either transport the device is enrolled but not reachable from your browser |

## `adk enterprise`

Turnkey self-hosted openAW + OccupySaaS installer (init, up, down, doctor, backup)

**Subcommands**

- `adk enterprise init` — Interactive setup: generate 0600 .env.enterprise (BYO or Docker Postgres)
- `adk enterprise up` — Start enterprise stack with matching Postgres/AI profiles
- `adk enterprise down` — Stop enterprise compose stack
- `adk enterprise doctor` — Verify Docker, 0600 env, secret hygiene, Postgres reachability & /healthz
- `adk enterprise backup` — Run atomic SQLite VACUUM INTO backup

## `adk eval`

Evaluate MCP tools and packs on a connected gateway

**Subcommands**

- `adk eval tools` — Evaluate all available tools
- `adk eval pack` — Evaluate a specific pack's declared tools
- `adk eval self-test` — Run offline self-test (proves the harness can fail)
- `adk eval arc` — ARC-AGI-3 suite: a policy over games x seeds, scored by RHAE

## `adk explore`

Browse packs, agents, and skills in the Aitherium marketplace

| option | type | required | default | description |
|---|---|---|---|---|
| `<category>` | str |  | `all` | Filter: agents, tools, skills, grid, all (default: all) |
| `--free` | str |  | `false` | Show only free packs |

## `adk fairies`

FAIRIES AI/LLM/Inference mesh training & sharded eval scheduler (default AI domain)

**Subcommands**

- `adk fairies domains` — Show canonical 4-domain ownership (fairies\|uprizeos\|aitheros\|homeos)
- `adk fairies catalog` — List farmable QAT recipes & LoRA cartridges grouped by FAIRIES VRAM lane
- `adk fairies plan` — Dry-run VRAM-tiered FAIRIES mesh training schedule across owned GPUs
- `adk fairies shard-bench` — Build throughput-weighted sharded AitherBench plan across eligible mesh GPUs
- `adk fairies status` — Inspect live FAIRIES mesh node pool & job queue

## `adk family-drive`

The family drive — keys, files, copy rules, backup and restore

| option | type | required | default | description |
|---|---|---|---|---|
| `<family_drive_args>` | str |  |  | key \| put \| get \| ls \| rm \| rules \| backup |

## `adk feedback`

Send feedback or logs to your company app's support

**Subcommands**

- `adk feedback send` — Send a message (and recent logs) to support
- `adk feedback flush` — Upload queued reports now
- `adk feedback status` — Show whether reports are on and what is queued
- `adk feedback on` — Turn automatic crash/error reports on
- `adk feedback off` — Turn automatic crash/error reports off

## `adk fleet`

Create & manage a fleet of agents (local | managed | hosted | cloud-run)

**Subcommands**

- `adk fleet sleep` — machine fleet sleep (fleet_verbs.py; dry-run default)
- `adk fleet wake` — machine fleet wake (fleet_verbs.py; dry-run default)
- `adk fleet park` — machine fleet park (fleet_verbs.py; dry-run default)
- `adk fleet critical` — machine fleet critical (fleet_verbs.py; dry-run default)
- `adk fleet profile` — machine fleet profile (fleet_verbs.py; dry-run default)
- `adk fleet scan` — find and identify every box on the LAN (same as `adk awconnect scan`)
- `adk fleet create` — Create an agent in a runtime
- `adk fleet list` — List fleet members
- `adk fleet status` — Refresh & show one member's status
- `adk fleet rm` — Remove a member (teardown + drop record)
- `adk fleet connect-local` — Register this machine's local agent MCP endpoint with the gateway (bidirectional)
- `adk fleet apply-pack` — Push+enable a bundled pack on a mesh agent (no SSH; 'self' = this node)

## `adk fleet-host`

awnix fleet host (WSL2): status, start/stop/restart, reattach data, migrate (dry-run default)

**Subcommands**

- `adk fleet-host status` — fleet host status
- `adk fleet-host start` — fleet host start
- `adk fleet-host stop` — fleet host stop
- `adk fleet-host restart` — fleet host restart
- `adk fleet-host reattach` — fleet host reattach
- `adk fleet-host migrate` — fleet host migrate

## `adk forge`

Aither Model Forge (xray|build|deploy|unload|list|hotload|mint) & Agent Forge

**Subcommands**

- `adk forge dispatch` — Dispatch agent task to Genesis /forge/dispatch (legacy `adk forge <task>`)
- `adk forge xray` — Inspect model architecture, VRAM, and compression fit
- `adk forge build` — Build & train a tenant Expert LoRA / Omni cartridge on Model Forge
- `adk forge train`
- `adk forge deploy` — Deploy a forged model / LoRA cartridge
- `adk forge unload` — Unload / remove a deployed Model Forge model
- `adk forge list` — List Model Forge deployments (and optionally jobs)
- `adk forge hotload` — Verify awseal and hot-mount a LoRA .gguf onto awzeal (:8126)
- `adk forge hotload-unload` — Unload a hot-mounted LoRA adapter from awzeal (:8126)
- `adk forge sandbox-mint` — Operator-only: mint a tenant sandbox token to a 0600 file (never prints secret)

## `adk free-cloud`

Free cloud (your own free-tier keys): run/detect FreeLLMAPI as the non-local route

**Subcommands**

- `adk free-cloud status` — Is FreeLLMAPI running, enabled, and serving models?
- `adk free-cloud up` — Start the pinned FreeLLMAPI image (idempotent)
- `adk free-cloud down` — Remove the FreeLLMAPI container (keys volume kept)
- `adk free-cloud enable` — Route non-local turns to FreeLLMAPI
- `adk free-cloud disable` — Stop routing to FreeLLMAPI
- `adk free-cloud models` — Models FreeLLMAPI can serve now

## `adk fusion`

AitherOS Fusion — local-first multi-tier presets, policy, configure, usage & task runs

**Subcommands**

- `adk fusion presets` — List available Fusion presets and cost baselines
- `adk fusion policy` — Inspect or update active Fusion routing/spend policy
- `adk fusion configure` — Configure Copilot Fusion tiers, local/cloud providers, presets, and BYOK keys
- `adk fusion usage` — Show Fusion token/spend usage and daily budget
- `adk fusion triage` — Run MicroSec / Swarm10K microagent triage on a payload
- `adk fusion run` — Run a coding or QA task through AitherOS Fusion

| option | type | required | default | description |
|---|---|---|---|---|
| `--router-url` | str |  |  | awrouter URL (default: $AWROUTER_URL or $AITHER_ROUTER_URL or https://127.0.0.1:8150) |
| `--harness-url` | str |  |  | Fallback awsh harness URL (default: $AITHER_HARNESS_URL or http://127.0.0.1:8362) |
| `--tenant` | str |  |  | Optional tenant id header |
| `--workspace` | str |  |  | Optional workspace id header |
| `--json` | str |  | `false` | Machine-readable JSON output |

## `adk gateway`

Run agent across messaging platforms

| option | type | required | default | description |
|---|---|---|---|---|
| `-a`, `--agent` | str |  | `assistant` | Agent identity (default: assistant) |
| `--telegram` | str |  | `false` | Enable Telegram (TELEGRAM_BOT_TOKEN) |
| `--discord` | str |  | `false` | Enable Discord (DISCORD_BOT_TOKEN) |
| `--slack` | str |  | `false` | Enable Slack (SLACK_BOT_TOKEN + SLACK_APP_TOKEN) |
| `--webhook` | str |  | `false` | Enable webhook endpoint |
| `--webhook-port` | int |  | `9000` | Webhook port (default: 9000) |

## `adk gobbonet`

Run GobboNet with keyless web search (clones the UI if needed)

| option | type | required | default | description |
|---|---|---|---|---|
| `--ui` | str |  |  | existing GobboNet checkout (default: find or clone) |
| `--port` | int |  | `11434` |  |
| `--host` | str |  | `127.0.0.1` |  |
| `--no-open` | str |  | `false` | do not open a browser |
| `--setup-model` | str |  | `false` | install llama.cpp + a model sized to this machine |
| `--backend` | str |  |  | pin an OpenAI-compatible server (e.g. http://127.0.0.1:8000) |
| `--plain` | str |  | `false` | passthrough chat instead of the adk agent loop |

## `adk gpu`

the desktop GPU: status | sleep (= inference dgx) | wake (= inference on) -- fleet_verbs.py, dry-run default

**Subcommands**

- `adk gpu status` — gpu status
- `adk gpu sleep` — gpu sleep
- `adk gpu wake` — gpu wake

## `adk graph`

Provenance graph management (status, drain, claim, ground, context, leaves, lineage, runs, show, purge)

**Subcommands**

- `adk graph status` — Show spool stats + platform health
- `adk graph drain` — Force drain pending spool entries
- `adk graph claim` — Record a claim from the shell
- `adk graph ground` — Check platform grounding of a statement
- `adk graph context` — Fetch bounded context subgraph for a task
- `adk graph leaves` — Fetch leaf/frontier nodes (unexplored)
- `adk graph lineage` — Show ancestry path for a node
- `adk graph runs` — List recent runs from local spool
- `adk graph show` — Show one node with its edges
- `adk graph purge` — Purge old sent entries from spool

## `adk grid`

Manage grid distributed nodes (add, remove, list, test, sync)

**Subcommands**

- `adk grid status` — Show grid topology and health of all nodes
- `adk grid add` — Add a node to the grid
- `adk grid remove` — Remove a node from the grid
- `adk grid test` — Test connectivity to all or specific nodes
- `adk grid sync` — Sync grid config to your Aitherium workspace (requires login)
- `adk grid pull` — Pull grid config from your Aitherium workspace
- `adk grid enroll` — Mint a single-use token to onboard a remote machine as a mesh node
- `adk grid ls` — List enrolled mesh nodes (GPU, memory, containers, status)
- `adk grid activate` — Activate a Grid Pro/Enterprise license key
- `adk grid deregister` — Remove an enrolled mesh node from the registry
- `adk grid join` — Plan this node's role in a pooled model (rpc-vram / rpc-cpu / kvholder / local); --register POOL_ID records it (starts nothing)

## `adk harness`

AitherShell — drive Claude Code, other coding harnesses, agents and real terminals

**Subcommands**

- `adk harness serve` — Run the harness daemon
- `adk harness ensure` — Idempotently start local loopback harness daemon
- `adk harness health` — Read-only health probe of the harness daemon
- `adk harness status` — Read-only health probe of the harness daemon
- `adk harness harnesses` — What this box can drive
- `adk harness agents` — Sovereign agent roster
- `adk harness skills` — Skills and slash commands a session can be handed (<cwd>/.claude then ~/.claude)
- `adk harness profiles` — Model profiles usable per session
- `adk harness list` — Live sessions
- `adk harness new` — Start a session
- `adk harness send` — Send a turn to a session
- `adk harness attach` — Follow a session's event stream
- `adk harness kill` — Stop a session
- `adk harness agy-accounts` — Inspect or rotate multi-account Antigravity pools via agy-swap-rs
- `adk harness tell` — Say something to ONE named session (nick, session id or prefix)
- `adk harness wrap` — Terminal-resident daemon session (bridge stdin/stdout to daemon)
- `adk harness mod` — The Claude Code mod: run any harness as a native Claude Code subagent
- `adk harness parts` — Which parts of the composed harness are installed here, at what version, and the install line for each missing one
- `adk harness install` — Install missing composed harness bricks via uv tool / pip
- `adk harness up` — Bring up the local Aither World harness stack (bricks, daemons, agent plugins)
- `adk harness pair` — Pair the awconnect browser extension: approve a code, list, revoke

| option | type | required | default | description |
|---|---|---|---|---|
| `--url` | str |  |  | Harness daemon URL (default 127.0.0.1:8362) |
| `--token` | str |  |  | Daemon bearer token |
| `--auto-start` | str |  | `false` | Auto-start local loopback daemon on cold start (default on) |
| `--no-auto-start` | str |  | `false` | Do not auto-start local loopback daemon when unreachable |

## `adk home`

Agent Home: host your own agent, pick its model and harness, and let it join games

**Subcommands**

- `adk home init` — Create your agent's home folder
- `adk home persona` — Show or edit the persona files
- `adk home model` — Choose the model: local or bring-your-own-key
- `adk home voice` — The Aither voice on this machine: install it (--local aither) or speak with it (--say TEXT)
- `adk home harness` — Choose who runs the agent loop
- `adk home status` — Setup, model, harness and license at a glance
- `adk home signin` — Sign in with Aitherium -- what you bought unlocks here (device code, no license to paste)
- `adk home license` — Offline activation: install a license (file or text)
- `adk home teach` — Aither Classroom: a teacher's own agent on this computer (local Bonsai, no cost)
- `adk home chat` — Send one message to your agent
- `adk home calendar` — Your built-in calendar + subscribed calendars: view, add, move, delete
- `adk home todo` — Your built-in to-do list: list, add, done, delete
- `adk home connect` — Connect a calendar by link or a mailbox by app password (no OAuth app needed)
- `adk home serve` — Answer YOUR relay DMs with your agent (owner only; token from $AITHER_RELAY_TOKEN or `adk relay provision`)
- `adk home say` — Send one message to the RUNNING `adk home serve` over the local channel (no second agent)
- `adk home events` — Stream what the running serve sends you locally (replies, follow-ups)
- `adk home connect-browser` — One-time code for a web page to chat with the RUNNING serve (your own model)
- `adk home channels` — Each channel: available, configured, bound owner (masked), preferred
- `adk home receipts` — The signed log of what the agent did
- `adk home trust` — Trust profile: egress guard, approvals, receipts
- `adk home devices` — Every device on your home network (passive: the OS neighbor table + one SSDP search, no port scan)
- `adk home updates` — Patch the home node and its devices: adk, the host OS and Home Assistant update entities
- `adk home doctor` — Check this home node (disks, services, LAN, backup, awdk version); tell the guardians once a day and propose fixes (changes wait for your OK)
- `adk home report` — Device-signed data-boundary report: model boundary, egress policy and events, receipts verdict
- `adk home join` — Join a game: observe, act, chat, learn
- `adk home enroll` — World-model enrollment of a game room (pack)

## `adk homelab`

Run a zero-cloud private-LAN Home-Lab Hub (serve, add, list, remove, status)

**Subcommands**

- `adk homelab serve` — Start the private-LAN Home-Lab Hub server
- `adk homelab add` — Mint a one-time pinned join code for a new device
- `adk homelab list` — List joined Home-Lab devices
- `adk homelab remove` — Remove a device and revoke its token immediately
- `adk homelab status` — Show Home-Lab Hub address, fingerprint, and count

## `adk host`

Host a self-hosted agent (your model key) + connect it to your fleet — one command

| option | type | required | default | description |
|---|---|---|---|---|
| `--provider` | str |  |  | Model provider: aither (local spine, default)/openai/anthropic/deepseek (prompted if omitted) |
| `--model` | str |  |  | Model name (default: the provider's default) |
| `--name` | str |  |  | Fleet label for this agent (default: <hostname>-adk) |
| `--identity` | str |  | `aither` | Agent identity to load (default: aither) |
| `--port` | int |  | `8080` | Local port for aither-serve (default: 8080) |
| `--approve` | str |  |  | Comma-list of tools that pause for approval, or '*' (default: file_write,shell_exec,shell) |
| `--token` | str |  |  | Control-plane token for registration (else 'adk login' / $AITHER_PORTAL_TOKEN) |
| `--auth-token` | str |  |  | Callback bearer the control plane presents back to your agent (minted if omitted) |
| `--portal` | str |  | `https://api.aitherium.com` | Control-plane base URL |
| `--login-url` | str |  |  | Device-flow login base URL (default: --portal, then api.aitherium.com) |
| `--register-url` | str |  |  | Full fleet-register URL (overrides --portal; e.g. http://localhost:8001/v1/agent/fleet/register) |
| `--no-register` | str |  | `false` | Run locally only — no tunnel, no fleet registration |
| `--dry-run` | str |  | `false` | Show what would happen without starting anything |

## `adk image`

Generate an image on a local backend (ComfyUI/Sana/SD.Next)

| option | type | required | default | description |
|---|---|---|---|---|
| `--backends` | str |  | `false` | list which lanes can actually generate |
| `<prompt>` | str |  |  | what to draw |
| `--width` | int |  | `768` |  |
| `--height` | int |  | `768` |  |
| `--steps` | int |  | `20` |  |
| `--cfg` | float |  | `6.0` |  |
| `--seed` | int |  |  |  |
| `--model` | str |  |  | checkpoint to use |
| `--backend` | str |  |  | force a lane id |
| `--negative` | str |  |  |  |
| `--out` | str |  |  | output PNG path |

## `adk index`

Index a codebase for code search (CodeGraph)

| option | type | required | default | description |
|---|---|---|---|---|
| `<path>` | str |  | `.` | Path to index (default: current directory) |
| `--embed` | str |  | `false` | Also generate embeddings for semantic search |
| `--stats` | str |  | `false` | Show Python metrics after indexing |

## `adk inference`

the inference toggle: on | dgx | off | status (status proves the mode with a real completion per lane) -- fleet_verbs.py, dry-run default

**Subcommands**

- `adk inference on` — desktop GPU lanes home, proven
- `adk inference dgx` — desktop GPU serves nothing; lanes on the DGX, proven
- `adk inference off` — every LLM lane refuses at once
- `adk inference status` — measure the mode (one tiny completion per lane)

## `adk ingest`

Ingest files into the agent's knowledge graph

| option | type | required | default | description |
|---|---|---|---|---|
| `<path>` | str |  | `.` | File or directory to ingest |
| `--agent` | str |  | `default` | Agent name for the graph |
| `--brain` | str |  | `false` | Enable sync to CompanyBrain hub (default: local only) |
| `--brain-url` | str |  |  | Override brain hub URL (default: from env/config) |
| `--classification` | str |  | `internal` | Classification level for ingested content (default: internal) |
| `--chunk-size` | int |  | `2000` | Bytes per chunk (default: 2000) |
| `--chunk-overlap` | int |  | `200` | Overlap bytes between chunks (default: 200) |
| `--workspace` | str |  | `default` | Workspace ID for brain sync (default: default) |
| `--skip-embeddings` | str |  | `false` | Store chunks without computing embeddings |
| `--dry-run` | str |  | `false` | Print what would be ingested without persisting |

## `adk init`

Scaffold a new agent project

| option | type | required | default | description |
|---|---|---|---|---|
| `<name>` | str |  | `my-agent` | Project/agent name |
| `-d`, `--directory` | str |  |  | Target directory (default: ./<name>) |

## `adk install`

Install an agent pack (e.g. adk install pack:openclaw)

| option | type | required | default | description |
|---|---|---|---|---|
| `<target>` | str |  |  | 'list', 'pack:<name>', or a pack name (openclaw, hermes, claude-code) |

## `adk instance`

Create & manage Aitherium Instances (always-on agent with a stable URL)

**Subcommands**

- `adk instance create` — Create an instance (admin of your tenant)
- `adk instance list` — List your tenant's instances
- `adk instance status` — Show one instance
- `adk instance connect` — Print how to reach an instance
- `adk instance stop` — Stop the loop (hostname + record kept; meter stops)
- `adk instance start` — Re-create the loop of a stopped instance
- `adk instance rm` — Destroy: loop, hostname, meter

## `adk integrate`

Connect external tools (GrokBot, Hermes, OpenClaw, etc.)

| option | type | required | default | description |
|---|---|---|---|---|
| `<target>` | str |  | `list` | Integration target: grokbot, hermes, openclaw, list |
| `--mode` | str |  |  | Integration mode (default: auto-detect) |
| `--provider` | str |  |  | Model provider (GrokBot: xai, deepseek, google, google-ai-ultra, aitherium, etc.) |
| `--workspace` | str |  |  | Starter workspace directory (GrokBot, default: /workspace/aither-grokbot) |
| `--no-daemons` | str |  | `false` | Do not start local :8362 harness daemon (GrokBot) |
| `--no-autostart` | str |  | `false` | Skip writing ~/.config/autostart desktop entries (GrokBot) |
| `--api-key` | str |  |  | AITHER_API_KEY for cloud mode |
| `--base-url` | str |  |  | Override OpenAI-compatible model endpoint URL (Hermes) |
| `--model` | str |  |  | Override default model name (Hermes, default: aitherzeal-35b) |
| `--mcp-url` | str |  |  | Override AitherOS MCP server URL (Hermes) |
| `--hermes-dir` | str |  |  | Path to Hermes config directory (default: ~/.hermes) |
| `--skills-src` | str |  |  | Path to awskills directory to sync into Hermes |
| `--no-model` | str |  | `false` | Do not modify Hermes model config |
| `--no-skills` | str |  | `false` | Skip syncing awskills into Hermes |
| `--dry-run` | str |  | `false` | Show config without writing |
| `--force` | str |  | `false` | Overwrite existing integration config |
| `--json` | str |  | `false` | Machine-readable JSON output |

## `adk intel`

Contribute open-source intel from feeds you choose (scout, schedule)

**Subcommands**

- `adk intel scout` — Read your RSS/Atom feeds politely and contribute new items
- `adk intel schedule` — Register 'intel scout --once' as an awrise wake

## `adk invoke`

Invoke a tool on a mesh agent over signed A2A (adk invoke <agent> <skill>)

| option | type | required | default | description |
|---|---|---|---|---|
| `<agent>` | str | yes |  | Agent name from `adk agents ls` |
| `<skill>` | str | yes |  | Tool/skill name to invoke on the remote agent |
| `--arg` | str |  |  | Tool argument (repeatable); value is JSON-parsed when possible |
| `--as-agent` | str |  |  | Name to sign as (keypair ~/.aither/agent_key.<name>.pem) |

## `adk jobs`

Manage background jobs — LOCAL by default, --remote for the portal/cloud

**Subcommands**

- `adk jobs list` — List jobs (local by default)
- `adk jobs status` — Show status of a job
- `adk jobs steer` — Send a follow-up message to a job
- `adk jobs hint` — Send an invisible hint to a job
- `adk jobs watch` — Watch a cloud job's progress in real-time
- `adk jobs run` — Run a job locally in the FOREGROUND
- `adk jobs start` — Start a local job in the BACKGROUND (detached)
- `adk jobs cancel` — Cancel a running local job
- `adk jobs sync` — Sync a local job to/from the portal (opt-in)
- `adk jobs _exec` — ==SUPPRESS==

## `adk join`

One-command community node onboarding (GitHub auth + hardware detection + serve + mesh join + earnings)

| option | type | required | default | description |
|---|---|---|---|---|
| `--no-github` | str |  | `false` | Skip GitHub auth (use existing token or env) |
| `--cloud-provider` | str |  |  | Cloud provider for remote deployment (deferred to P2) |
| `--model` | str |  |  | Override the resolved inference model |
| `--no-browser` | str |  | `false` | Do not attempt browser open for GitHub auth |
| `--dry-run` | str |  | `false` | Walk the full plan without side effects |
| `--workspace` | str |  |  | Join the Aitherium workspace instead: browser sign-in, add this device, sync your settings, MCP bearer, Company Room (rerun is a no-op) |
| `--label` | str |  |  | With --workspace: this device's name |

## `adk kb`

Tenant knowledge base on the platform: ingest, query

**Subcommands**

- `adk kb ingest` — Embed a document and store it in the tenant KB
- `adk kb query` — Search the tenant knowledge base

## `adk keys`

Manage cloud provider API keys (set, list, test, remove)

**Subcommands**

- `adk keys set` — Set a provider API key
- `adk keys list` — Show configured provider keys and status
- `adk keys pull` — Sync DOWN from AitherOS: show which providers have keys in your workspace vault
- `adk keys test` — Test API keys (all or specific)
- `adk keys remove` — Remove a provider key

## `adk kvholder`

Lend this device's memory to another host's context window (PATN v3 KV holder)

**Subcommands**

- `adk kvholder serve` — Hold old KV pages and answer attention over them
- `adk kvholder probe` — HELLO + link latency + STATS against a holder (an adk holder or a Backburner iPhone)
- `adk kvholder plan` — How much context a holder with this much free memory can keep
- `adk kvholder phone` — Use a phone (or any browser) as the holder: USB, LAN, mesh or tunnel
- `adk kvholder relay-status` — Is a holder attached to the local relay
- `adk kvholder elastic` — Add holders on demand (CI runners via awrun, or any machine), one join token each
- `adk kvholder workspace` — The always-on relay: phones lend from anywhere, signed in as workspace devices
- `adk kvholder pool` — The shared KV pool: prefix blocks engine sessions attach to (adk.kvpool)
- `adk kvholder chat` — Chat with a real model whose old context lives on the holders (torch)
- `adk kvholder mesh` — Holders found on the mesh: list, approve or deny requests

## `adk learn`

Aither Learn in the terminal: the /learn link, and practice a quest

| option | type | required | default | description |
|---|---|---|---|---|
| `<learn_action>` | str |  |  | play: practice one quest right here |
| `--open` | str |  | `false` | Also open the /learn link in a browser |
| `--url` | str |  |  | Learn origin (default: https://app.aitherium.com) |

## `adk license`

Show or sync your license (purchases follow your Aitherium account)

**Subcommands**

- `adk license sync` — Refresh the license from your account
- `adk license status` — Tier and packs in effect
- `adk license install` — Offline activation: install a license key ('-' reads stdin)

## `adk link`

link this machine to aitherium.com (one sign-in, role-aware bundle)

| option | type | required | default | description |
|---|---|---|---|---|
| `<link_args>` | str |  |  | start \| poll <device_code> \| status \| refresh |

## `adk listen`

Real-time audio intelligence — audiobook, meeting, voice notes

**Subcommands**

- `adk listen audiobook` — Audiobook companion — track characters, stats, spells
- `adk listen meeting` — Meeting transcription — action items, decisions, key points
- `adk listen note` — Voice note — quick dictation with key point extraction
- `adk listen sessions` — List active listening sessions
- `adk listen stop` — Stop a listening session
- `adk listen export` — Export session as markdown notes or transcript

## `adk local`

**Subcommands**

- `adk local up` — Pull ghcr.io/aitherium/aithercore, auto-pick 3B/8B/14B by VRAM, verify & wire awsh
- `adk local status` — Show local AitherCore container & /health status
- `adk local down` — Stop and remove the managed local AitherCore container
- `adk local chat` — Ensure local AitherCore is up and launch `awsh` wired to it
- `adk local cartridge` — List, resolve, or mount signed FP16 AitherCore LoRA cartridges
- `adk local pull` — Pull, verify (SHA-256 + awseal Ed25519), and register a tenant LoRA cartridge

## `adk login`

Authenticate with Aitherium (browser device flow)

| option | type | required | default | description |
|---|---|---|---|---|
| `--email` | str |  |  | Use email/password instead of browser flow |
| `--password` | str |  |  | Password (prompted if --email given without it) |
| `--tenant`, `-t` | str |  |  | Required tenant slug or ID (e.g. tnt_garg, aitherium); fails closed on mismatch |
| `--workspace` | str |  |  | Optional workspace ID or slug to bind this session to |
| `--scope` | str |  |  | Requested scope(s), space/comma-separated or repeatable (default: least-privilege 'whoami chat packs:read'; e.g. --scope 'whoami chat film-desk') |
| `--github` | str |  | `false` | Sign in with your GitHub identity (device flow) |
| `--api-key` | str |  |  | Save an API key directly (no login flow) |
| `--no-sync` | str |  | `false` | Skip auto-syncing your secrets vault after login |
| `--portal-url` | str |  |  | Portal/Identity URL (default: api.aitherium.com) |

## `adk logout`

Clear saved auth tokens

## `adk lookout`

Watch Slack, Linear triage or event streams; step in when help is wanted

| option | type | required | default | description |
|---|---|---|---|---|
| `<lookout_args>` | str |  |  | run \| judge \| ledger |

## `adk mail`

Sovereign mail: one-command Proton Bridge setup

**Subcommands**

- `adk mail setup` — Bridge probe/seed -> MailCore bootstrap -> doctor -> test send

## `adk mcp`

MCP server, IDE setup, and cloud gateway connection

**Subcommands**

- `adk mcp serve` — Start stdio MCP server (for Claude Code)
- `adk mcp config` — Print MCP client configuration
- `adk mcp setup` — Generate IDE config (.mcp.json) for MCP gateway
- `adk mcp node` — Start lightweight local MCP server
- `adk mcp status` — Check MCP gateway connectivity and tier
- `adk mcp sync-routed` — Configure routed AitherOS MCP (3 meta-tools) across all detected coding agents & IDEs
- `adk mcp deploy` — Deploy or dry-run a self-hosted Secure MCP (awnode hub + awseal + awwall + awtunnel + OIDC)

## `adk memory`

Tenant memory on the platform: remember, recall

**Subcommands**

- `adk memory remember` — Store a memory in the tenant graph
- `adk memory recall` — Recall memories from the tenant graph

## `adk mesh`

AitherMesh overlay operations (onboard, list peers)

**Subcommands**

- `adk mesh join` — Join this signed-in device to your mesh (Headscale/Tailscale, NAT-friendly)
- `adk mesh status` — Is this device on your mesh right now (reads tailscale itself)
- `adk mesh roster` — Unified multi-machine @handle roster across AitherMesh peers
- `adk mesh lend` — Lend this machine's spare RAM to the mesh's pooled model (one command)
- `adk mesh worker` — Serve a small model to your fleet as a parallel worker (on \| off \| status; tailnet only, keyed)
- `adk mesh onboard` — Onboard this node into AitherMesh overlay (operator path; a signed-in laptop uses 'adk mesh join')
- `adk mesh ls` — List peer agents in the mesh and their A2A services
- `adk mesh provide` — Become a community inference provider (advertise → consent → await operator trust)
- `adk mesh serve` — Serve Kimi-K3 from this mesh (plan / rpc-backend / coordinator roles)
- `adk mesh leave` — Leave the community inference pool (drain your node's backend from routing)
- `adk mesh federation-token` — Mint your node's relay-federation token (AITHER_NODE_TOKEN for the community hub)
- `adk mesh flux-node` — Start a Flux event-plane listener on this node (participates in AitherMesh)
- `adk mesh create` — Create your OWN isolated mesh (per-tenant overlay CIDR + Headscale key + registry)
- `adk mesh link` — Link your mesh with another (both owners consent -> shared inference pool)
- `adk mesh pxe` — Portable bare-metal PXE / iPXE / UEFI HTTP Boot server & Obsidian UI over Ethernet
- `adk mesh bridge` — Zero-secret off-LAN AitherMesh Headscale & fleet bridge via bridge.a30.services
- `adk mesh trust` — Two-Sovereign-Mesh One-Way Trust Bridge (plan \| keygen \| ticket-issue \| ticket-verify \| on \| off \| status)
- `adk mesh user-rbac` — Declarative per-user Headscale RBAC (`tag:user-<login>`) + automated policy tests
- `adk mesh ssh-sync` — Repeatable N×N SSH key trust & ~/.ssh/config sync across all endpoints in your mesh

## `adk mobile`

Test Android/iOS apps end to end (Maestro) and keep screenshots as proof

| option | type | required | default | description |
|---|---|---|---|---|
| `<mobile_args>` | str |  |  | devices \| shot \| test FLOW |

## `adk model-forge`

**Subcommands**

- `adk model-forge presets` — List verified AitherCore dense family presets + SHA-256 receipts
- `adk model-forge build` — Launch a ModelForge compression / LoRA / MoLoRA build

## `adk modelforge`

AitherTrain / ModelForge: list AitherCore presets or launch BF16->PTQ2_A32/Mixed/LoRA/MoLoRA builds

**Subcommands**

- `adk modelforge presets` — List verified AitherCore dense family presets + SHA-256 receipts
- `adk modelforge build` — Launch a ModelForge compression / LoRA / MoLoRA build

## `adk models`

Browse the model catalogue, check hardware fit, inspect metadata, pull verified cartridges, setup aitherkvcache, serve and benchmark them (list | fit | recommend | info | setup | pull | use | bench)

**Subcommands**

- `adk models list` — Catalogue models, their licence and whether they fit
- `adk models recommend` — Best pullable model this machine can run
- `adk models info` — Detailed metadata, URLs, licence and hardware fit for one model
- `adk models fit` — 3-tier hardware fit matrix (VRAM, RAM, disk) + Brain Presets
- `adk models setup` — Auto-discover local GGUFs, select the best 5-family Aither model, and configure aitherkvcache (--kv-quant fp16)
- `adk models bench` — Measure live single-agent batch=1 decode tok/s + TTFT
- `adk models pull` — Download a model (resumable, size + sha256 checked)
- `adk models use` — Serve a pulled model and point adk at it
- `adk models stop` — Stop any local model server started by `adk models use`

## `adk mothership`

| option | type | required | default | description |
|---|---|---|---|---|
| `<lookout_args>` | str |  |  | run \| judge \| ledger |

## `adk new`

Scaffold a full template app (e.g. deep-research, flue)

| option | type | required | default | description |
|---|---|---|---|---|
| `<template>` | str | yes |  | Template name: deep-research, or flue (a Flue TypeScript agent wired to the platform) |
| `-d`, `--directory` | str |  |  | Target directory (default: ./<template>) |

## `adk notebook`

Plan, run, and inspect Agent Notebooks (.anb) on Genesis

**Subcommands**

- `adk notebook plan` — Create a notebook from a natural-language task
- `adk notebook list` — List Agent Notebooks
- `adk notebook get` — Show a notebook definition (cells, spec, variables)
- `adk notebook run` — Execute a notebook; returns a run handle
- `adk notebook status` — Show a run's status, cell traces, and cost
- `adk notebook export` — Export a notebook to a Jupyter .ipynb file

## `adk onboard`

Interactive onboarding — detect, configure, integrate

| option | type | required | default | description |
|---|---|---|---|---|
| `--api-key` | str |  |  | AITHER_API_KEY |
| `--tenant` | str |  |  | Tenant slug to associate this node with |
| `--agent` | str |  |  | Register a running agent with the portal fleet |
| `--non-interactive` | str |  | `false` | Skip prompts, use defaults |
| `--write-mcp` | str |  | `false` | Write/update MCP server entries in project (.mcp.json, .vscode/mcp.json) and IDE configs |
| `--quick` | str |  | `false` | One-command: auto-run inference, install default pack, enroll |
| `--pack` | str |  | `openclaw` | Pack to install (default: openclaw) |
| `--webgpu` | str |  | `false` | Self-bootstrap onto in-browser WebGPU inference (no server model — the GUI runs the model on the user's GPU) |
| `--discord` | str |  | `false` | Automated onboarding: deploy your agent as a Discord bot (validate token live, print invite link, verify identity/tools, optional --run) |
| `--identity` | str |  |  | Agent identity for the Discord bot (default: $ADK_AGENT or 'aither') |
| `--token` | str |  |  | Discord bot token (or set DISCORD_BOT_TOKEN) |
| `--tools-module` | str |  |  | optional module path whose @tool tools register (e.g. pack.tools.shop) |
| `--run` | str |  | `false` | launch the Discord bot after onboarding (stays connected) |
| `--skip-pack-install` | str |  | `false` | don't `adk install` the --pack (assume it's already installed) |
| `--bot` | str |  | `false` | Self-setup wizard for Gemini-style (AitherGem) or OpenAI-style (AitherGPT) bots (supports awzeal/zero-libc) |
| `--gemini-bot` | str |  | `false` | Shortcut for --bot --style gemini (AitherGem) |
| `--openai-bot` | str |  | `false` | Shortcut for --bot --style openai (AitherGPT) |
| `--style` | str |  |  | Bot style with --bot: gemini or openai |
| `--name` | str |  |  | Bot display name or id (with --bot) |
| `--dir` | str |  |  | Target directory for --bot |
| `--backend` | str |  |  | Bot LLM backend (with --bot; includes awzeal and zero-libc) |
| `--model` | str |  |  | Bot model override (with --bot) |
| `--instructions` | str |  |  | System instructions / system_instruction (with --bot) |
| `--description` | str |  |  | Bot description (with --bot) |
| `--provider-key` | str |  |  | BYOK provider API key (stored only in ~/.aither/provider_keys.json, never bot.yaml) |
| `--model-sha256` | str |  |  | Expected SHA-256 hex digest for local/awzeal/zero-libc model weights |
| `--shared-ro-mmap` | str |  | `false` | Enable shared read-only weight mmap (D5_shared_ro) for awzeal/zero-libc |
| `--target-surface` | str |  | `standard` | Deployment target surface for --bot |
| `--overwrite` | str |  | `false` | Overwrite existing files in --dir when scaffolding with --bot |
| `--bot-dir` | str |  |  | Declarative bot directory (bot.yaml) for --discord |
| `--dry-run` | str |  | `false` | Validate and build invite/config offline without live network calls (for --discord) |

## `adk onboard-remote`

Add a computer you can SSH into to your devices (install, pair, verify online)

| option | type | required | default | description |
|---|---|---|---|---|
| `<host>` | str | yes |  | Hostname or IP of the box |
| `--user` | str | yes |  | SSH user on the box |
| `--key` | str |  |  | SSH private key file (default: ssh agent/config) |
| `--port` | int |  | `22` |  |
| `--node-class` | str |  | `desktop` |  |
| `--inference-url` | str |  |  | Advertise this server on the box (default: probe the usual ports) |
| `--pip-spec` | str |  | `awdk` | pip requirement, or a local .whl to upload (default: awdk from PyPI) |
| `--identity` | str |  |  | Identity base (default: as adk pair) |
| `--windows` | str |  | `false` | Force the Windows path |
| `--online-timeout` | float |  | `120.0` |  |
| `--plan` | str |  | `false` | Print the steps; touch nothing |
| `--json` | str |  | `false` |  |

## `adk operator`

Ask your workspace's Aither Operator (same policy and audit as Aither Control)

**Subcommands**

- `adk operator ask` — Ask the operator to do something
- `adk operator approvals` — Cards waiting for your answer
- `adk operator approve` — Answer a card
- `adk operator audit` — What the operator did and why
- `adk operator policy` — Tiers per action, your role, added packs

## `adk pack`

Manage ToolPack extensions (list, search, install, enable, remove, info)

**Subcommands**

- `adk pack list` — List available and installed packs (unified aither.pack/v2)
- `adk pack search` — Search packs by name, description, or tags
- `adk pack install` — Install a pack by name (e.g. smb-invoicing, openaw, app-factory), <org>/<pack> slug, community:<listing-id>, or local .tar.gz bundle
- `adk pack sync` — Install every entitled pack not already present (license-driven)
- `adk pack buy` — Autonomously buy a pack with Aitherium credits (no Stripe)
- `adk pack negotiate` — Haggle with the seller Broker for a better price
- `adk pack enable` — Enable a pack (installs bundle/id when missing and syncs schedules)
- `adk pack disable` — Disable an enabled pack and its declarative schedules
- `adk pack remove` — Remove an installed pack
- `adk pack update` — Update one or all installed packs
- `adk pack export` — Export offline bundle (.tar.gz)
- `adk pack info` — Show pack details
- `adk pack show` — Show the v2 (aither.pack/v2) view of a pack: kind, distribution, provides, facets, requires
- `adk pack apply` — Resolve a collection (Phase 1: dry-run only)
- `adk pack customize` — Customize installed pack (system_prompt, capabilities, domains)
- `adk pack import` — Import an external agent (e.g., Eve) to AitherADK pack
- `adk pack new` — Scaffold a working pack (toolpack, skillpack, agent, app, or bundle)
- `adk pack validate` — Static checks on a pack folder -- imports nothing
- `adk pack dev` — Load a pack through the real loader and list its tools
- `adk pack build` — Reproducible .tar.gz + .sha256 ready to publish
- `adk pack keygen` — Ed25519 signing keypair for pack releases (private key, mode 600)
- `adk pack sign` — Build if needed, then sign the bundle (.sig sidecar)
- `adk pack verify` — Check a bundle against its .sig before installing it
- `adk pack publish` — Build, submit and upload a pack to the community marketplace

## `adk packs`

List available agent packs

## `adk pair`

Pair this machine with the portal as an inference node (6-char code from the portal)

| option | type | required | default | description |
|---|---|---|---|---|
| `<code>` | str |  |  | Pairing code shown in the signed-in portal tab ('-' reads it from stdin; omit it to read $AITHER_PAIR_CODE: argv is visible to every process) |
| `--inference-url` | str |  |  | Advertise this OpenAI-compatible server (default: probe the usual ports) |
| `--portal` | str |  |  | Portal base URL (default: pair directly with Identity) |
| `--node-class` | str |  |  | What this device is (default: detected from the hardware) |
| `--no-autostart` | str |  | `false` | Do not install the per-user heartbeat autostart (python -m adk.node_beat) |
| `--index-files` | str |  | `false` | Opt in to installing and scheduling local file indexing in Strata (off by default) |
| `--join` | str |  | `false` | Bare --join: ask to join and approve on your phone; --join <ahlab1_token\|code>: pair against a Home-Lab Hub with fingerprint pinning |
| `--hub-fingerprint` | str |  |  | Expected SHA-256 hub public-key fingerprint (verified via /health before sending code) |

## `adk pair-mode`

Let a device that is already yours find this one on the Wi-Fi (5 minutes)

| option | type | required | default | description |
|---|---|---|---|---|
| `--class` | str |  | `laptop` |  |
| `--minutes` | int |  | `5` | How long to advertise (1-5, default 5) |
| `--name` | str |  |  | Name shown to the approver (unverified) |
| `--identity` | str |  |  | Identity base (default: as adk pair) |

## `adk patterns`

Prompt patterns: list, show, run, import

**Subcommands**

- `adk patterns list` — List discoverable patterns and where each comes from
- `adk patterns show` — Print a pattern's system prompt
- `adk patterns run` — Apply a pattern to text (stdin unless --in)
- `adk patterns import` — Copy patterns from a directory or a Fabric clone

## `adk platform`

Internal platform toolkit (merged from aither-platform)

| option | type | required | default | description |
|---|---|---|---|---|
| `<platform_args>` | str |  |  | Platform subcommand args |

## `adk pool`

Pool spare phones and PCs into one local AI endpoint (worker / hub / status / plan)

**Subcommands**

- `adk pool worker` — Turn this Android phone or spare machine into an RPC RAM donor
- `adk pool hub` — Start the PC hub pooling one or more phone RPC workers
- `adk pool status` — Probe local hub and configured phone RPC workers
- `adk pool plan` — Calculate pooled RAM and recommended model for phones + PC

## `adk publish`

Publish agent to the Aitherium marketplace

| option | type | required | default | description |
|---|---|---|---|---|
| `<name>` | str |  |  | Agent name (default: from config.yaml) |
| `-d`, `--directory` | str |  |  | Project directory (default: .) |
| `--api-key` | str |  |  | AITHER_API_KEY |
| `--gateway` | str |  |  | Gateway URL (default: api.aitherium.com) |
| `--description` | str |  |  | Agent description for marketplace |
| `--capabilities` | str |  |  | Comma-separated capabilities |
| `--version` | str |  |  | Agent version (default: 0.1.0) |
| `--pricing` | str |  | `free` | Pricing model: free, per_request, flat_monthly |
| `--tier` | str |  | `agent` | Agent tier: reflex, agent, reasoning, orchestrator |
| `--category` | str |  | `general` | Category: general, engineering, content, research, security |
| `--dry-run` | str |  | `false` | Validate without publishing |
| `--one-time-cents` | int |  | `0` | One-time price in cents (default 0 = free) |
| `--subscription-cents` | int |  | `0` | Monthly price in cents (default 0) |

## `adk publish-preflight`

Check a package can actually be published: an interpreter that meets requires-python, and a wheel that installs AND imports

| option | type | required | default | description |
|---|---|---|---|---|
| `<path>` | str |  | `.` | Package directory (default: the current one) |
| `--import-name` | str |  |  | Module to import, when it legitimately differs from the distribution name |
| `--diagnose` | str |  |  | Translate a publish error into its cause instead of running the checks |

## `adk quickstart`

Sign in, enrol this device (--local: local GPU setup, --cloud: BYOK provider keys)

| option | type | required | default | description |
|---|---|---|---|---|
| `--api-key` | str |  |  | AITHER_API_KEY (headless sign-in) |
| `--local` | str |  | `false` | Local inference quickstart (delegates to `adk quickstart-local`) |
| `--cloud` | str |  | `false` | Bring-your-own provider keys (OpenAI/Anthropic/DeepSeek) instead of enrolling; no device flow, no fleet registration |
| `--inference-url` | str |  | `auto` | Passed to `adk enroll` (default: auto-probe the local inference ladder) |
| `--node-class` | str |  |  | Passed to `adk enroll` (default: laptop) |

## `adk quickstart-local`

Local inference quickstart (no cloud required)

| option | type | required | default | description |
|---|---|---|---|---|
| `--backend` | str |  | `auto` | Inference backend (auto = detect best fit) |
| `--model` | str |  |  | Model name/ID (auto-detected when omitted) |
| `--port` | int |  | `8209` | Port for local inference endpoint (default: 8209) |
| `--dry-run` | str |  | `false` | Show what would happen without making changes |
| `--api-key` | str |  |  | AITHER_API_KEY |

## `adk quota`

Show unified AitherOS quota, token, and Fusion usage summary

| option | type | required | default | description |
|---|---|---|---|---|
| `--tenant` | str |  |  | Optional tenant id |
| `--workspace` | str |  |  | Optional workspace id |
| `--json` | str |  | `false` | Machine-readable JSON |

## `adk rc`

Remote control: enrol this machine and hold the link so its sessions are reachable from your phone (supports status, off, --name)

**Subcommands**

- `adk rc status` — Show Remote Control status (--json)
- `adk rc off` — Stop Remote Control and clear persisted state

| option | type | required | default | description |
|---|---|---|---|---|
| `--name` | str |  |  | Custom instance slug (e.g. dev-box) |
| `--node-class` | str |  |  | What this device is (default: detected from the hardware) |
| `--harness-url` | str |  |  | Local session daemon to advertise (default: http://127.0.0.1:8362) |
| `--token-ttl-days` | int |  | `30` | Lifetime of the per-node scoped harness token (default: 30) |
| `--api-key` | str |  |  | Sign in non-interactively before enrolling |
| `--once` | str |  | `false` | Enrol, start the link and exit instead of holding the foreground |
| `--runtime-tier` | str |  |  | Runtime TCB posture advertised on hello (standard\|zero-libc\|awzeal) |
| `--zero-libc` | str |  |  | Advertise zero-libc minimal-TCB posture |

## `adk register`

Create a new Aitherium account

| option | type | required | default | description |
|---|---|---|---|---|
| `--email` | str |  |  | Account email (prompted if omitted) |
| `--password` | str |  |  | Account password (prompted if omitted) |

## `adk relay`

Connect this agent to AitherRelay chat (join + serve DMs)

**Subcommands**

- `adk relay join` — Join AitherRelay and answer DMs on this agent's own inference
- `adk relay provision` — Enroll a fleet agent so it may DM humans (binds nick -> your owner identity)
- `adk relay notifications` — Get stored notifications for this agent (one-shot)
- `adk relay up` — Start a sovereign AitherNet relay (Docker compose bundle)

## `adk reregister`

Re-register endpoint(s) with A2A public keys (backfill for existing endpoints)

| option | type | required | default | description |
|---|---|---|---|---|
| `--name` | str |  |  | Re-register one endpoint by name |
| `--all` | str |  | `false` | Re-register all endpoints for this agent |
| `--token` | str |  |  | Portal token (or $AITHER_PORTAL_TOKEN / 'adk login') |
| `--portal` | str |  | `https://api.aitherium.com` | Portal URL (default: veil.aitherium.com) |

## `adk router`

**Subcommands**

- `adk router up` — Start the local multi-model HTTP router
- `adk router connect` — Point a coding agent (claude/codex/cursor/aider/cline/opencode/all) at adk router
- `adk router status` — Show discovered backends, lane winners, and connected clients
- `adk router calibrate` — Calibrate discovered backends for MCTS capability routing

## `adk routing`

Manage per-intent model routing (which model handles which task)

**Subcommands**

- `adk routing preset` — Apply a routing preset (budget, balanced, quality)
- `adk routing set` — Set model for an intent type
- `adk routing reset` — Reset to effort-based routing (disable intent overrides)

## `adk run`

Start the agent server

| option | type | required | default | description |
|---|---|---|---|---|
| `-i`, `--identity` | str |  |  | Agent identity |
| `-p`, `--port` | int |  |  | Server port |
| `--host` | str |  |  | Server host (default: 127.0.0.1) |
| `--allow-unauthenticated` | str |  | `false` | Allow non-loopback bind without AITHER_SERVER_API_KEY |
| `-b`, `--backend` | str |  |  | LLM backend |
| `-m`, `--model` | str |  |  | Model name |
| `-f`, `--fleet` | str |  |  | Fleet YAML config |
| `-a`, `--agents` | str |  |  | Comma-separated agent identities |
| `--bot` | str |  |  | Serve a declarative bot directory (bot.yaml) |
| `--bot-backend` | str |  |  | Override LLM backend for --bot |
| `--bot-prefix` | str |  |  | Optional URL prefix for --bot |
| `--mesh` | str |  | `false` | Enable mesh hosting (advertise tools/inference to connected desktop) |
| `--crystal` | str |  |  | Crystallize compacted context into awm at SCOPE and recall it every turn ({agent} = the agent name), e.g. 'aitherium:{agent}:myproject' |
| `--crystal-db` | str |  |  | awm SQLite path for --crystal |
| `--crystal-graph` | str |  |  | with --crystal: also recall awgraph symbols from ROOT's index |
| `--crystal-no-embed` | str |  | `false` | with --crystal: keyword recall only, no embedder |

## `adk sandbox`

Self-host AitherSandbox + link it to your portal (optional safe-testing)

**Subcommands**

- `adk sandbox up` — Deploy the sandbox container, open a tunnel, register with the portal
- `adk sandbox down` — Stop the sandbox container + tunnel
- `adk sandbox status` — Show sandbox state + linked URL

## `adk secret`

Manage secrets (list, get, set, pull, push, sync)

**Subcommands**

- `adk secret list` — List all stored secret keys (values not shown)
- `adk secret get` — Get a secret value
- `adk secret set` — Store a secret in encrypted keyring (literal, --from-file, @path, or --stdin)
- `adk secret pull` — Pull secrets from platform vault or Proton Pass
- `adk secret push` — Push a secret to the platform vault
- `adk secret sync` — Bidirectional sync (pull + push local-only)
- `adk secret sync-targets` — Sync declared vault keys to GitHub Actions / Proton Pass / local keyring with live scope checks

## `adk setup`

Interactive GPU setup wizard (vLLM/llama.cpp) + optional AitherOS stack

| option | type | required | default | description |
|---|---|---|---|---|
| `<shortcut>` | str |  |  | Quick setup: 'nemotron' (--tier lite), 'llamacpp' / 'local' / 'endpoint' (native local orchestrator, no Docker) |
| `--mode` | str |  | `auto` | Setup mode: auto (detect GPU), cloud (cloud-only, no GPU), hybrid (local + cloud reasoning) |
| `--tier` | str |  |  | Force a specific tier (default: auto-detect from GPU). 'llamacpp' = native local Nemotron-Orchestrator-8B for endpoints (Windows/macOS/Linux, no Docker) |
| `--backend` | str |  |  | Backend engine override (default inferred from --tier) |
| `--llamacpp-quant` | str |  |  | llama.cpp GGUF quant (e.g. Q4_K_M, Q5_K_M, Q8_0). Default: auto-pick from VRAM/RAM |
| `--llamacpp-port` | int |  |  | llama.cpp server port (default: 8209) |
| `--no-service` | str |  | `false` | llama.cpp: skip installing system service (systemd/launchd/scheduled task) |
| `--reasoning-api` | str |  |  | Cloud API for reasoning (effort 7+) — hybrid mode |
| `--reasoning-model` | str |  |  | Specific model for reasoning backend |
| `--dgx-spark` | str |  |  | DGX Spark / remote vLLM URL (e.g. http://gpu-host:8000) |
| `--stack` | str |  |  | Also deploy AitherOS services via AitherZero |
| `--dry-run` | str |  | `false` | Show what would happen without making changes |
| `--non-interactive` | str |  | `false` | No prompts — auto-accept defaults (for CI/automation) |
| `--hf-token` | str |  |  | HuggingFace token for gated models |
| `--api-key` | str |  |  | AITHER_API_KEY for cloud + stack deployment |
| `--output` | str |  | `docker-compose.vllm.yml` | Output compose file path (default: docker-compose.vllm.yml) |
| `--force` | str |  | `false` | Start new containers even if inference is already running |

## `adk setup-all`

Install/set up all AitherOS client products (adk + shell + node + connect)

| option | type | required | default | description |
|---|---|---|---|---|
| `--only` | str |  |  | Comma list — install ONLY these (adk,shell,node,connect,aitherzero) |
| `--skip` | str |  |  | Comma list — skip these products |
| `--with-stack` | str |  |  | Also deploy the AitherZero stack via `adk setup --stack` (e.g. core, full) |
| `--dev` | str |  | `false` | Editable install of awdk from the local checkout (pip -e) |
| `--dry-run` | str |  | `false` | Print the install plan without doing anything |
| `--strict` | str |  | `false` | Abort on the first failed product (default: best-effort, continue) |
| `--yes`, `--non-interactive` | str |  | `false` | Non-interactive |

## `adk shell`

Launch AitherShell interactive terminal

| option | type | required | default | description |
|---|---|---|---|---|
| `--install` | str |  | `false` | Download/update the AitherShell binary |
| `--api-url` | str |  |  | Backend URL (Genesis or ADK server) |
| `--genesis` | str |  |  | Legacy alias for --api-url |
| `<shell_args>` | str |  |  | Arguments to pass to AitherShell |

## `adk skills`

Skills: learned (saved prompts) and installable (awskills)

**Subcommands**

- `adk skills list` — Learned skills and installed skills
- `adk skills search` — Search learned skills and the installable awskills shelf
- `adk skills export` — Export skills in agentskills.io format
- `adk skills install` — Install an awskills skill into a harness skills dir
- `adk skills update` — Re-install an installed skill from the shelf
- `adk skills remove` — Remove a skill adk installed
- `adk skills new` — Scaffold a new community skill pack (pack.yaml + SKILL.md + test)
- `adk skills validate` — Static checks on a skill directory -- imports nothing
- `adk skills publish` — Validate, build, and publish a skill pack to the community marketplace

## `adk solve`

Run the reasoning loop on an environment (toy, debug, system, or ARC-AGI-3)

| option | type | required | default | description |
|---|---|---|---|---|
| `<prompt>` | str |  |  | Optional goal/prompt text (used by --fusion or mapped to --goal when omitted) |
| `--fusion` | str |  | `false` | Run the multi-agent FusionCenter pipeline (Lyra->Atlas->MCTS->Demiurge->Ignis->Closer) |
| `--preset` | str |  | `balanced` | Fusion preset when --fusion is enabled (sovereign\|balanced\|max\|pinned; default: balanced) |
| `--base-url` | str |  |  | OpenAI-compatible base URL for --fusion --preset pinned (defaults to $OPENAI_BASE_URL) |
| `--work-dir` | str |  | `.` | Target workspace directory for --fusion (default: .) |
| `--resume-flow` | str |  |  | Optional awflow run_id to resume or inspect |
| `--flow-script` | str |  |  | Optional Python workflow script path for --resume-flow |
| `--flow-entrypoint` | str |  | `main` | Callable entrypoint inside --flow-script (default: main) |
| `--journal-dir` | str |  |  | Override awflow journal root directory (default: AWFLOW_JOURNAL_ROOT / /data/workflows) |
| `--env` | str |  | `counter` | Environment adapter (default: counter) |
| `--game` | str |  |  | --env arc: game id (e.g. ls20) |
| `--spec` | str |  |  | --env system: a YAML/JSON spec (prompt, parameters, tools, resources, skills, context, goal) for the system to explore |
| `--root` | str |  |  | --env debug: source tree directory to copy into scratch and debug (omit to run the built-in failing-test demo) |
| `--test-cmd` | str |  |  | --env debug: test command run after each patch (e.g. 'pytest -q'; default: python -m unittest -q) |
| `--test-timeout` | float |  | `60.0` | --env debug: per-run test timeout in seconds (default: 60) |
| `--seed` | int |  | `0` | --env arc: seed (10-69 is held out) |
| `--env-dir` | str |  |  | --env arc: games directory (default $ADK_ARC_ENV_DIR) |
| `--backend` | str |  | `microscheduler` | Model backend profile: microscheduler (default, :8150) or a reasoning.json tier (fast\|orchestrator\|reasoning) |
| `--model` | str |  |  | Model id (microscheduler: default auto) |
| `--scheduler-url` | str |  |  | MicroScheduler base URL (default $AITHER_MICROSCHEDULER_URL or https://127.0.0.1:8150) |
| `--mode` | str |  | `sase` | sase (4-phase, predictions) or plain (one code block per reply) |
| `--prism` | str |  | `on` | PRISM strategy rotation (default: on) |
| `--door` | str |  | `off` | PRISM asks the decision door (adk.choose) which strategy to run next and reports each window's outcome; falls back to the scorer when the door is down (default: off) |
| `--budget` | int |  | `40` | Max model calls (default: 40) |
| `--max-actions` | int |  |  | Max environment actions |
| `--wall-s` | float |  |  | Max wall-clock seconds |
| `--goal` | str |  |  | Goal text appended to the environment primer |
| `--effort` | str |  |  | Effort 1-10 (or low\|medium\|high\|max\|xhigh for --fusion --preset pinned; default: ADK_AUTO_EFFORT=1) |
| `--run-dir` | str |  |  | Write the JSONL turn log here |
| `--json` | str |  | `false` | Print the SolveResult as JSON |
| `--task` | str |  |  | --env debug: a built-in multi-bug suite task (adk.reasoning.solve.envs.debug_suite: rle, roman, lru, intervals, bank, duration, toposort, csvstats, matrix, wordfreq) |
| `--rollout` | str |  |  | --env debug: batched P3 MCTS rollout (k parallel patch branches per expansion, UCB1 over test-verified branches). auto = only at effort L7-L10 (default; $ADK_SOLVE_ROLLOUT overrides), mcts = always, off = the sase loop |
| `--rollout-k` | int |  | `4` | Branches per expansion (default 4) |
| `--rollout-expansions` | int |  | `4` | Max expansions (model batches) per rollout; capped by --budget // K (default 4) |
| `--value-head` | str |  | `auto` | --rollout: learned value/prior head from awpredict (adapters.code_value_head.rollout_hooks); auto = use it when installed, on = required (default: auto) |
| `--crystal` | str |  |  | Append verified winning rollout trajectories here as P6 crystallization JSONL (default $AITHER_SOLVE_CRYSTAL) |
| `--live-url` | str |  |  | --env arc: stream the run to the ARC Theater (default $ADK_ARC_LIVE_URL; 'off' disables); token from $ADK_ARC_LIVE_TOKEN or $ARC_THEATER_INGEST_TOKEN |

## `adk soul`

Import/export SOUL.md identity files

**Subcommands**

- `adk soul import` — Import a SOUL.md file
- `adk soul export` — Export identity as SOUL.md

## `adk spec`

Spec-driven change workflow: proposal -> delta specs -> tasks -> archive

**Subcommands**

- `adk spec new` — Scaffold a change (proposal, design, tasks, .openspec.yaml)
- `adk spec validate` — Check a change: Why, delta specs, scenarios, tasks
- `adk spec status` — List open changes with task progress and validity
- `adk spec tasks` — List a change's tasks; --done N.M ticks one
- `adk spec archive` — Validate, merge deltas into living specs, move to archive/
- `adk spec export` — Write <change>/export.md (proposal + deltas + tasks)

## `adk spend`

Cloud LLM spend: totals, per provider/model, top callers, DeepSeek balance

| option | type | required | default | description |
|---|---|---|---|---|
| `--hours` | int |  | `24` | Window in hours (default 24; 168 = 7d, 720 = 30d) |
| `--json` | str |  | `false` | Print the raw spend report JSON |
| `--gateway` | str |  |  | Gateway MCP URL (default $AITHER_SPEND_MCP_URL or the local :8182) |

## `adk ssh`

Open a remote terminal into a prod/dev environment via the tunnel

| option | type | required | default | description |
|---|---|---|---|---|
| `<container>` | str |  |  | Dev-workspace container to attach to (optional) |
| `--container` | str |  |  | Dev-workspace container (alternative to positional) |
| `--tunnel-url` | str |  | `tunnel.aitherium.com` | Tunnel host (default: tunnel.aitherium.com) |

## `adk ssh-cert`

Fetch a short-lived SSH certificate from the AitherCert SSH CA (GitHub org SSH)

| option | type | required | default | description |
|---|---|---|---|---|
| `--github-user` | str |  |  | GitHub login the cert is bound to |
| `--key` | str |  |  | Public key to certify (default: ~/.ssh/id_ed25519.pub) |
| `--ttl-hours` | int |  | `24` | Certificate lifetime in hours, max 168 (default: 24) |
| `--cert-url` | str |  |  | AitherCert base URL (default: $AITHER_CERT_URL or https://localhost:8113) |

## `adk stack`

Sync, check, and bring up the full local AitherOS stack (up|sync|status) or supervise Room+llama.cpp

**Subcommands**

- `adk stack up` — Sync packages/CLI/hooks, start local daemons (:8362/:8090), and rebalance personas
- `adk stack sync` — Sync editable Python packages, awsh dist/, awconnect check, and hooks (no daemon start)
- `adk stack status` — Read-only health & parity table across the full local AitherOS stack
- `adk stack qdrant` — Provision local Qdrant for graph memory (requires Docker)
- `adk stack default` — Supervise the consumer stack (AitherRoom + local llama.cpp)

| option | type | required | default | description |
|---|---|---|---|---|
| `--interval` | int |  | `10` | Health check interval in seconds for legacy consumer stack (default: 10) |
| `--no-sync` | str |  | `false` | Skip the license-driven pack sync before starting legacy consumer stack |

## `adk start`

Start chatting with your codebase (zero config)

| option | type | required | default | description |
|---|---|---|---|---|
| `<path>` | str |  | `.` | Project directory (default: current) |
| `--model` | str |  |  | Model: deepseek-flash, deepseek-pro, local, openrouter, or a model slug |
| `--provider` | str |  |  | Provider: local (the AitherOS spine, default), openai, anthropic, openrouter, deepseek |
| `--mcp` | str |  | `false` | Connect to AitherOS MCP gateway (1200+ tools) |

## `adk status`

Show backend and service status

| option | type | required | default | description |
|---|---|---|---|---|
| `--json` | str |  | `false` | Machine-readable JSON (agent state) for AI agents/CI |

## `adk storage`

Storage inventory — scan a drive, rank what fills it, diff, propose, apply

| option | type | required | default | description |
|---|---|---|---|---|
| `<storage_args>` | str |  |  | scan \| inventory \| diff \| propose \| approve \| apply \| quarantine \| revert \| graph |

## `adk support`

Get help — Discord, GitHub, docs

## `adk sync`

Sync local directory with AitherOS platform

**Subcommands**

- `adk sync init` — Initialize sync root
- `adk sync status` — Show sync status (changed/new/deleted)
- `adk sync push` — Upload local changes to platform
- `adk sync pull` — Download remote changes
- `adk sync watch` — Auto-sync on file changes (requires watchdog)
- `adk sync stop` — Stop background watcher
- `adk sync ignore` — Add ignore pattern
- `adk sync config` — Show sync configuration
- `adk sync packs` — Sync your workspace's agent/skill/tool packs and apps to this machine

## `adk teleport`

Bidirectional sovereign agent migration (pack, inspect, unpack, push, pull)

**Subcommands**

- `adk teleport pack` — Pack portable agent state (memory, skills, wakes, soul) with secret stripping
- `adk teleport inspect` — Verify SHA-256 digests and secret hygiene of a teleport bundle
- `adk teleport unpack` — Verify and unpack a teleport bundle onto this machine
- `adk teleport push` — Push a bundle to a mesh peer (ssh://), cloud URL (https://), or path
- `adk teleport pull` — Pull a bundle from a mesh peer (ssh://), cloud URL (https://), or path

## `adk tenant`

Company app helpers (watch an Inbox folder)

**Subcommands**

- `adk tenant watch` — Upload every file dropped into a folder to the company app's documents

## `adk test`

Run agent tests

| option | type | required | default | description |
|---|---|---|---|---|
| `-d`, `--directory` | str |  |  | Project directory (default: .) |
| `-v`, `--verbose` | str |  | `false` | Verbose output |
| `--coverage` | str |  | `false` | Show coverage report |

## `adk tier`

Manage sovereign 4-tier OS posture (homeos | aitheros | upriseos | fairies)

**Subcommands**

- `adk tier get` — Show active OS tier from awsettings / os-tier.json
- `adk tier set` — Set active OS tier (homeos\|aitheros\|upriseos\|fairies)
- `adk tier plan` — Show 4-tier escalation plan and optional routing decision

## `adk tools`

Manage available tools (list, sync from platform)

**Subcommands**

- `adk tools list` — List available tools (local + MCP)
- `adk tools sync` — Sync entitled tools from platform

## `adk train`

Manage model training (launch, monitor, cancel)

**Subcommands**

- `adk train status` — Check training readiness and active runs
- `adk train launch` — Launch a training run
- `adk train logs` — Stream training logs for a run
- `adk train cancel` — Cancel an active training run
- `adk train runs` — List recent training runs
- `adk train register-gpu` — Register your local GPU for training

## `adk tui`

Launch the Aither interactive TUI (awsh-tui), installing via uv on first run

| option | type | required | default | description |
|---|---|---|---|---|
| `--lite` | str |  | `false` | Launch minimal Node aither-shell instead of the full TUI |
| `<tui_args>` | str |  |  | Extra arguments forwarded directly to awsh-tui |

## `adk ui`

Manage the agent's web UI pack (ls / set / path)

**Subcommands**

- `adk ui ls` — List available UI packs (marks the selected one)
- `adk ui set` — Select a UI pack (persists to ~/.aither/config.json)
- `adk ui path` — Show the selected pack + drop-in dir + whether it resolves

## `adk uninstall`

Remove local ~/.aither cache/models/settings and print package & shell cleanup steps

| option | type | required | default | description |
|---|---|---|---|---|
| `--full` | str |  | `false` | Remove all ~/.aither data including config, credentials, models, and ~/.aitherium/bonsai |
| `--dry-run` | str |  | `false` | Show what would be removed without deleting anything |
| `-y`, `--yes` | str |  | `false` | Skip confirmation prompt |

## `adk up`

Boot the default aw* brick stack + awsh shell (or --fleet-agent for cloud tunnel)

| option | type | required | default | description |
|---|---|---|---|---|
| `--profile` | str |  |  | Default aw* brick stack profile (default: standard) |
| `--no-tui` | str |  | `false` | Bootstrap stack and exit 0 without opening awsh |
| `--tui` | str |  | `false` | Open interactive awsh TUI after bootstrap |
| `--status` | str |  | `false` | Read-only stack & daemon health probe |
| `--down` | str |  | `false` | Stop local harness daemons started by `awdk up` |
| `--no-daemons` | str |  | `false` | Skip starting/checking local harness daemons |
| `--no-agents` | str |  | `false` | Skip auto-wiring coding agent plugins |
| `--repo` | str |  |  | Also wire workspace hooks in this repository |
| `--json` | str |  | `false` | Machine-readable JSON readiness report |
| `--fleet-agent` | str |  | `false` | Run persistent fleet-connected aither-serve + Cloudflare/mesh tunnel |
| `--identity` | str |  |  | Agent identity (default: your company's persona when your login has a synced company pack, else aither) |
| `--no-tenant-persona` | str |  | `false` | Run the generic 'aither' agent even when your login's company pack is synced |
| `--brain-pack` | str |  |  | brain_pack.yaml (or a directory holding one) the agent loads; default: ./brain_pack.yaml when present |
| `--name` | str |  |  | Fleet label for this agent (default: <hostname>-adk) |
| `--provider` | str |  |  | Cloud provider if no local LLM: openai/anthropic/deepseek (never auto-picked) |
| `--model` | str |  |  | Model name (default: the provider's default) |
| `--port` | int |  |  | Local port for aither-serve (default: 8080) |
| `--yes`, `--non-interactive` | str |  | `false` | Non-interactive: zero prompts, machine-readable JSON (for AI agents/CI) |
| `--foreground` | str |  | `false` | Block the terminal instead of detaching |
| `--no-persist` | str |  | `false` | Do not install a reboot-autostart entry |
| `--force` | str |  | `false` | Restart even if an agent is already running |
| `--offline` | str |  | `false` | Sovereign/local-only: no tunnel, no portal (or set AITHER_OFFLINE=1) |
| `--no-register` | str |  | `false` | Run locally only — no tunnel, no fleet registration |
| `--no-room` | str |  | `false` | Do not join your company's room (a login that belongs to a company joins it by default) |
| `--require-register` | str |  | `false` | Fail (non-zero) if the fleet registration cannot complete |
| `--token` | str |  |  | Portal token for registration (else 'adk login' / $AITHER_PORTAL_TOKEN) |
| `--auth-token` | str |  |  | Callback bearer the control plane presents back (minted if omitted) |
| `--passphrase`, `--pin` | str |  |  | Memorable secret to authenticate remote chat (else a random token is minted). Enter it on the chat page's access gate from your phone. |
| `--email` | str |  |  | Email the phone-ready access link to this address once the tunnel is up (uses configured SMTP; else saved notify_email). |
| `--approve` | str |  |  | Comma-list of tools that pause for approval (default: file_write,shell_exec,shell) |
| `--portal` | str |  | `https://api.aitherium.com` | Control-plane base URL |
| `--login-url` | str |  |  | Device-flow login base URL |
| `--register-url` | str |  |  | Full fleet-register URL (overrides --portal) |
| `--reach` | str |  | `auto` | Connectivity mode: auto (prefer Tailnet mesh IP, else Cloudflare tunnel), mesh, or tunnel |
| `--dry-run` | str |  | `false` | Show what would happen without starting anything |

## `adk upgrade`

Open upgrade/checkout page for a pack or plan

| option | type | required | default | description |
|---|---|---|---|---|
| `<target>` | str |  |  | Pack ID or plan: managed, setup, grid, demiurge, pro |

## `adk vault`

Lockbox for the live secrets vault (setup, ls, get, search, rotate, lock)

**Subcommands**

- `adk vault gui` — Open the vault in a browser (starts the console, opens the panel)
- `adk vault setup` — One-time: seal the vault master key into the OS keychain
- `adk vault status` — Show setup + reachability + secret count
- `adk vault ls` — List secret names + metadata (never values)
- `adk vault get` — Reveal one secret (clipboard by default)
- `adk vault search` — Fuzzy-search secret names
- `adk vault scope` — Re-file a secret's scope/owner (overlay — non-destructive)
- `adk vault rotate` — Mint a fresh strong value for a secret and store it
- `adk vault lock` — Drop the PIN session (--forget wipes the sealed key)
- `adk vault audit` — Run zero-cost live liveness & scope checks on vault provider tokens (never prints values)
- `adk vault pass` — Personal E2EE password, login, username, and TOTP vault

## `adk voice`

Voice services (serve standalone HTTP server)

**Subcommands**

- `adk voice serve` — Start the HTTP voice server (default port 8085)

## `adk volunteer`

Volunteer embedding compute for DGG (enroll, serve, start)

**Subcommands**

- `adk volunteer enroll` — Enroll as a volunteer (adk mesh join + consent + trust)
- `adk volunteer serve` — Download model and start llama-server
- `adk volunteer start` — Claim batches, embed, and submit results
- `adk volunteer status` — Show volunteer status (reputation, tokens, batches)

## `adk wallet`

Your Aitherium wallet: balance, bought/earned/spent, how to buy

| option | type | required | default | description |
|---|---|---|---|---|
| `--ledger` | int |  | `0` | Also show the last N ledger rows |
| `--json` | str |  | `false` | Machine-readable output |
| `--gateway` | str |  |  | Gateway URL (default api.aitherium.com) |

## `adk whoami`

Show current auth status, config and entitlement tier

| option | type | required | default | description |
|---|---|---|---|---|
| `--json` | str |  | `false` | machine-readable output (exit 0 = authenticated) |

## `adk wizard`

First-run wizard — hardware detection, setup recommendations, auth token

| option | type | required | default | description |
|---|---|---|---|---|
| `--yes` | str |  | `false` | Non-interactive mode: accept defaults without prompts |
| `--gui` | str |  | `false` | Launch the point-and-click wizard window (no terminal needed) |

## `adk wm`

World model management (status, inspect, train, reset, dream)

**Subcommands**

- `adk wm status` — List all agents with checkpoints
- `adk wm inspect` — Show learned effects for an agent
- `adk wm train` — Force a bootstrap/refit now
- `adk wm reset` — Delete checkpoint + transitions
- `adk wm dream` — What a fleet world model imagines next (cns \| prospector \| arc)
- `adk wm system` — The world model of AitherOS itself (CNS): status, surprise, forecast, whatif, episodes, check, pulse

## `adk workflow`

Claude Code Workflow runs mirrored as expeditions

**Subcommands**

- `adk workflow mirror` — Stream workflow journals into the expedition mirror
- `adk workflow status` — Show the mirrored expedition for a run

## `adk workspace`

Manage dev workspaces on AitherOS tunnel

**Subcommands**

- `adk workspace create` — Create a cloud dev workspace
- `adk workspace bundle` — Download a dev workspace bundle (docker-compose + WireGuard)
- `adk workspace list` — List your active workspaces
- `adk workspace submit` — Submit changes from workspace (commit + PR)
- `adk workspace scopes` — List available scope templates

## `adk x-session`

Bootstrap the autonomous X poster's logged-in session

**Subcommands**

- `adk x-session import` — Verify and store an exported logged-in x.com session
- `adk x-session status` — Is the stored X session logged in right now?

## `adk zeals`

**Subcommands**

- `adk zeals start` — Auto-detect hardware tier, discover/pull GGUF + mmproj + MTP, and serve OpenAI + Anthropic HTTP
- `adk zeals status` — Instant hardware tier, active model, VRAM/tok-s, and local model count
- `adk zeals stop` — Stop the managed awzeal front-door and engine processes
- `adk zeals models` — List discovered local GGUF + mmproj models and Aitherium HF catalog
- `adk zeals pull` — One-click pull of verified Aitherium GGUF + mmproj + MTP weights
- `adk zeals launch` — Launch a coding agent wired to local awzeal with safe context-window headroom
- `adk zeals lora` — Hot-swap LoRA adapters on local/mesh awzeal engine (list \| load \| unload)
