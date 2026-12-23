---
name: awkno
description: "The man page for the Aither World: look up any aw* brick, law or guide offline. Use on 'what does awX do', 'which brick handles Y', or before building a new aw* tool."
---

# awkno — man pages for the aw* stack

```bash
awkno                         # overview
awkno list                    # every topic: guides, bricks, stacks, laws
awkno awrise                  # one brick's page
awkno law 5                   # a numbered law
awkno -k "schedule"           # apropos search (like man -k)
awkno awgraph --json          # machine-readable page
```

`--plain` strips ANSI for piping. `awkno doctor` reports install/config state.

**Exit codes:** 0 even for an unknown topic (it prints a not-found line) — read the
output, not the code. `--self-test` is the only gate.

**Trap:** awkno pages describe the PUBLIC brick; for how a brick is wired in this
repo, read `AitherOS/packages/<brick>/README.md`. Before building anything new in
the family, `awkno -k <verb>` first — the brick you want may already exist.

## From "what does it do" to "it is running"

A page is half the answer — the other half is how the user gets it. After
`awkno <brick>`:

1. **Install it alone** — every brick is its own package, no account, no shell
   required: `pip install <brick>` (the install line is on the brick's page and in
   `adk harness parts`, which also lists what is missing here).
2. **Check its surface** — most bricks are both a CLI (`<brick> <verb>`) and an MCP
   stdio server (`<brick> mcp`, newline-delimited JSON-RPC 2.0 on stdout — what
   Claude Code, Codex, Cursor and a Rust/Go/TS harness all speak). Bricks with no
   `mcp` subcommand are CLI-only; exec them.
3. **Wire it** — either the full harness (`pip install awdk` → `adk harness parts` →
   `adk harness install` → `adk harness up`, which brings up `hookd`, `awsh` :8362,
   `aw-hub` and auto-wires Claude Code), or the bricks into the user's own harness.
   Lane map + the verified MCP table: `awdk/docs/BRICKS-IN-YOUR-HARNESS.md`.
4. **Say what is missing honestly** — `adk harness parts` is the inventory; an empty
   `which <brick>` means not installed, not broken.
