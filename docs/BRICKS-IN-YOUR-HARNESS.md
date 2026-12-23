# Bring your own harness — take the bricks, skip the shell

> You already have a TUI you like. You do not have to adopt `awsh`, the daemon at
> `:8362`, or a Python agent loop to get the parts that are actually hard to write:
> scoped memory, lease-safe git, a code graph, agent rooms, decision cards.
>
> **Every brick is its own install, its own CLI, and — where it matters — its own MCP
> stdio server.** A harness written in Rust, Go, TypeScript or bash talks
> newline-delimited JSON-RPC 2.0 to it and never sees Python.

This is the second lane into `awharness`. The first lane is the whole thing in three
commands (`adk harness up` — see the [Agent Dev Guide](AGENT_DEV_GUIDE.md)); this lane
takes the bricks without the shell.

---

## 1. Pick a lane

| | Full harness | Bricks only (this page) |
|---|---|---|
| Install | `pip install awdk && adk harness up` | `pip install <brick>` per brick |
| What runs | daemon `hookd`, `awsh` (:8362), `aw-hub`, agent plugins | nothing daemonised — each brick runs when you call it |
| Your TUI | `awsh` (or Claude Code / Antigravity auto-wired) | yours, untouched |
| Memory, git leases, code graph | composed and wired for you | you wire them over MCP or subprocess |
| Account needed | none (control plane optional) | none |

Both lanes install the **same** bricks from the same PyPI names. Moving from lane two
to lane one later is one command and no re-install — see §7.

---

## 2. What a brick gives you without Python code

Three surfaces, pick per brick:

1. **MCP over stdio** — the brick serves JSON-RPC 2.0 on stdin/stdout. This is the one
   a foreign harness wants; it is the same protocol Claude Code, Codex, Cursor,
   Antigravity and your own loop already speak.
2. **CLI** — every brick is a command (`awm recall`, `awgit lease`, `awrun submit` …).
   A harness that can `exec` can already use all of them.
3. **HTTP gateway** — when an `AitherMCPGateway` is running (`:8182`) it fronts the
   bricks' tools as one endpoint, so a remote harness needs one URL, not N spawns.

Nothing above requires you to `import adk`.

---

## 3. The MCP surface, brick by brick

Start each server with `<brick> mcp`. Verified against the current packages:

| brick | server command | extra needed | serves |
|---|---|---|---|
| `awm` | `awm mcp` | none — stdlib JSON-RPC | `awm_scope`, `awm_recall`, `awm_remember`, `awm_list`, `awm_history`, entities, `awm_world_state`, `awm_predict`, `awm_observe` |
| `awgit` | `awgit mcp` | none — stdlib JSON-RPC | `lease_acquire`, `blob_commit`, `fresh`, … |
| `awgraph` | `awgraph mcp` | `pip install "awgraph[mcp]"` | code graph: explore, callers, affected tests |
| `awrelay` | `awrelay mcp` | `pip install "awrelay[mcp]"` | agent relay rooms: read / post |
| `awdecide` | `awdecide mcp` | stdlib JSON-RPC | decision cards |
| `awfind` | `awfind mcp` | `pip install "awfind[mcp]"` | fast file/code search |
| `awprism` | `awprism mcp` | stdlib JSON-RPC | `diagnose()` — why a thing is failing |
| `awfocus` | `awfocus mcp` | `pip install "awfocus[mcp]"` | list / search / focus / message across sessions |
| harness plane | `python -m adk.harnesses.mcp_stdio` | `pip install awdk` | `serverInfo.name = "awsh"`: `awsh_health`, `awsh_sessions`, `awsh_session`, `awsh_wait`, `ask_credential`, … — the session/control-plane verbs, **without** starting the TUI |

Three honest notes:

- `awm`, `awgit`, `awdecide`, `awprism` implement the four methods that matter
  (`initialize`, `tools/list`, `tools/call`, `ping`) on the standard library on
  purpose — an agent's memory should not need a dependency resolve or a network to
  start. The SDK-backed ones (`awgraph`, `awrelay`, `awfind`, `awfocus`) need their
  `[mcp]` extra; that is the whole difference.
- The protocol rides **stdout only**. An SDK-backed brick may print a pydantic
  `IncompleteFieldDefinitionWarning` to stderr on start-up — ignore stderr, parse
  stdout, one JSON object per line.
- A brick that is not in the table has no stdio MCP surface yet; use its CLI. It is a
  one-line addition when a harness needs it (`add_parser("mcp")` → `mcp_server.py`,
  the pattern `awm` and `awgit` already follow).

### If a server refuses to start

```
The MCP server needs the `mcp` package: pip install "awgraph[mcp]".
```

That is deliberate: the brick raises instead of starting a server with no tools, because
to a client a server that serves nothing looks identical to a brick that has nothing to
offer. Install the extra and retry.

---

## 4. Wire it into your client

Any MCP client config — same shape everywhere (Claude Code `.mcp.json`, Codex, Cursor,
your own loader):

```json
{
  "mcpServers": {
    "awm":   { "command": "awm",   "args": ["mcp"] },
    "awgit": { "command": "awgit", "args": ["mcp"] },
    "awgraph": { "command": "awgraph", "args": ["mcp"] }
  }
}
```

For a harness that spawns servers itself, the whole contract is: spawn, write one JSON
line, read one JSON line per request. Nothing else.

```rust
// pseudo-Rust — the whole handshake
let mut child = Command::new("awm").arg("mcp").stdin(Stdio::piped()).stdout(Stdio::piped()).spawn()?;
writeln!(child.stdin, r#"{{"jsonrpc":"2.0","id":1,"method":"initialize",
  "params":{{"protocolVersion":"2025-06-18","capabilities":{{}},
  "clientInfo":{{"name":"my-harness","version":"0.1"}}}}}}"#)?;
// read one line -> {"result":{"serverInfo":{"name":"awm","version":"0.6.4"}, ...}}
```

`awm` answers on protocol `2025-06-18` (it also accepts `2024-11-05`, `2025-03-26`,
`2025-11-25`). `python -m adk.harnesses.mcp_stdio` answers on `2024-11-05`.

---

## 5. Prove a brick before you wire it (40 seconds)

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}' \
  | awm mcp
```

Expect exactly one line back:

```json
{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": false}}, "serverInfo": {"name": "awm", "version": "0.6.4"}, "instructions": "Scoped agent memory for this repository. ..."}}
```

Add a second line with `"method":"tools/list"` to see the tool names the harness will
get. If `initialize` comes back, the brick is ready; if you get prose instead of JSON,
you are reading the brick's own error and it is telling you what it needs.

---

## 6. What you give up by skipping `awsh`

Say it plainly so nobody is surprised later:

- **No daemon.** Nothing listens on `:8362`; there is nothing to attach to, list
  sessions from, or resume. You can still get the control-plane verbs over MCP
  (`python -m adk.harnesses.mcp_stdio`) — the verbs, not the TUI.
- **No auto-wiring.** `adk claude setup` / `adk antigravity setup` write your plugin
  and hook config; in this lane you write your own client config (§4).
- **No `wrap` / `attach` / `tell`** across sessions, and no hookd turn hooks.
- **You keep** every brick's actual capability: the scoped memory writes, the lease
  protocol, the code graph, the rooms, the decision cards, the artifact store.

If a project already has its own agent loop, this lane is the right one — a second
harness competing with yours is not a feature.

---

## 7. Add the harness later without re-installing anything

Same bricks, same PyPI names:

```bash
pip install awdk
adk harness parts            # what is installed, at what version, install line for each missing one
adk harness install          # install the missing composed bricks (uv tool / pip)
adk harness up               # bring up the daemons (hookd, awsh :8362, aw-hub) + auto-wire agent plugins
```

`adk harness parts` is also the honest inventory of the lane you are in: 12 of 15
installed reads as twelve bricks you already have over MCP or CLI and three you do not.

---

## 8. Which bricks are worth taking first

- **`awm`** — the one that pays off on day one. Scoped memory that refuses to
  silently overwrite another session's fact, with history kept per slot. Stdlib only,
  MCP out of the box: `awm_recall` before debugging, `awm_remember` after.
- **`awgit`** — leases on a shared checkout so two agents in the same worktree do not
  clobber each other; `blob_commit` commits exactly the paths you name.
- **`awgraph`** — the code graph: explore the repo and answer "what breaks if I change
  this" before editing, not after.
- **`awrelay`** — rooms, so agents on different harnesses can coordinate in one place.
- **`awrecurse` / `awrun`** — decompose a hard task; submit and supervise jobs. CLI
  only today, so exec them.

Look one up before you build anything: `awkno <brick>` is the offline man page for any
brick, law or guide, and `awkno -k <verb>` is apropos.

---

## 9. The contract, in one sentence

The bricks are the product; the shell is one client of them. Speak MCP stdio or exec
the CLI and you have the full experience minus the parts you did not want.
