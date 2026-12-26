# GobboPack

`gobbonet` · version `4.2.9` · 66.2 KB

**[Download gobbonet-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/gobbonet-4.2.9.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/gobbonet-4.2.9.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/gobbonet-4.2.9.tar.gz
tar xzf gobbonet-4.2.9.tar.gz
python gobbonet/install.py
```

Installs to `~/.aither/packs/gobbonet/`, which adk discovers with no
configuration. The installer verifies the pack is discoverable rather than
assuming it. adk itself:

```bash
pip install aither-adk
```

## About

GobboNet (Elodine / GoblinCorps, MIT) is a local-first chat client: pick a
model, open a page, talk. Nothing leaves the machine. Its maintainer has
publicly described what it is NOT good at, and the list is specific:

"Can not: be a complex agent ... run an intense harness ... reliably
produce code outside context limits [most agents have special sauce to
handle this]"
"Will soon be able to: produce more complex file structures [spreadsheets,
slides, etc] ... group chat where multiple AIs speak to the other ... read
text it generates back to you"

This pack is that harness, offered so those stay strengths of GobboNet rather
than a rewrite of it. The "special sauce" is not a secret: it is a turn loop
that keeps a working set small and re-derivable, so a long task does not
depend on everything fitting in one window.

THE CONSTRAINT THAT SHAPES EVERYTHING BELOW: GobboNet's value is that it runs
on YOUR machine with no account. An integration that quietly needs a hosted
service would take the product's whole point away. So this pack is built to
run against the user's OWN local model, and every capability that genuinely
cannot be local is marked optional and degrades to a clear message rather
than a broken feature.

## Contents

```
README.md
agent.yaml
agentic.py
backend.py
brain_pack.yaml
campaign_memory.py
cards.py
catalog.py
illustrate.py
launch.py
models.py
realm_journal.py
retrieval.py
server.py
```

---

# GobboNet on aither-adk

Run [GobboNet](https://github.com/ElodineOfficial/GobboNet) (Elodine / GoblinCorps; MIT through 1.5.3, AGPL-3.0 from 1.7)
with an agent engine behind it — keyless web search, conversation persistence, and model
weights without a HuggingFace account — entirely on your own machine.

**GobboNet's engine is not modified.** You clone it yourself, from the MIT fork, which adds only our browser adapter (in-browser Bonsai, local-model detection) beside it. This pack is the
engine; their UI, character cards and extension seams stay exactly as they are.

**It also runs on macOS and Linux.** GobboNet ships `launch.bat`, `fileserver.ps1` and
three more PowerShell scripts, so the app is Windows-bound today — not because the UI is,
but because five scripts are. This pack replaces them: `server.py` covers the launcher and
the file server, and `models.py` serves the four endpoints behind the model picker
(`/models-list.json`, `/active-model.json`, `/swap-model`, `/swap-status`). The UI is
unchanged and does not know the difference.

---

## Set it up (three commands, no account)

```bash
pip install aither-adk
git clone https://github.com/ElodineOfficial/GobboNet   # or your preferred MIT-1.5.3 fork (override via AITHER_GOBBONET_REPO)
python -m adk.packs.gobbonet.server --ui ./GobboNet --port 11434
```

Open `http://127.0.0.1:11434/chat.html`.

Then in GobboNet's settings, point search at the same server:

```
SEARCH_URL=http://127.0.0.1:11434/web_search
```

That is the whole setup. No sign-up, no API key, no hosted service — including ours.
Bound to loopback by default; local-first is the point, not a setting.

Check the install with `adk doctor`.

---

## Why this exists

GobboNet's maintainer has been specific about where it stops:

> *"Can not: be a complex agent … run an intense harness … reliably produce code outside
> context limits [most agents have special sauce to handle this]"*

And its front page promises **"No account, no sign-up, no email"** — while web search asks
for a hosted search account and an API key.

adk supplies the engine half. The parts that matter:

### Web search with no account

adk ships keyless DuckDuckGo search through a maintained client, and the pack serves it on
the contract GobboNet already speaks —
`POST {"query","max_results"}` → `{"results":[{title,url,content}]}`.

Worth being blunt about why this needs a package at all: **there is no keyless search
endpoint that answers a bare HTTP client.** Measured — `searx.be?format=json` returns HTML
(public instances disable the JSON API), Mojeek 403s, Marginalia 302s, and DuckDuckGo's
HTML endpoint answers a plain client with a bot interstitial containing no results. Every
working option is a maintained Python or Node client. That is exactly why GobboNet reached
for a keyed hosted search, and why *installing something that has a maintained client* is
the fix rather than writing another scraper.

We had that lesson the expensive way: our own scraper kept returning 3/3 results with
**empty** snippets after DuckDuckGo changed their markup — titles and URLs still parsed, so
nothing failed. A stale scraper does not break, it **thins**, and the model reads the result
as "the web had nothing useful."

### Conversation persistence

GobboNet's `/state` endpoint uses raw `fetch`, so a browser-side shim structurally cannot
serve it — which is why an unserved GobboNet shows `sync error: HTTP 404` and saves nothing.
This is a real HTTP server, so `/state` round-trips to a JSON file beside your UI folder.

### Semantic retrieval

`/v1/embeddings` is the semantic half of GobboNet's hybrid retriever. Without it, upstream
falls back to tag matching **silently** — quality drops and nothing says so. Wire an
embeddings model through a custom `Engine` (below) and that half comes back.

### Model weights without HuggingFace

```python
from adk.models import mirror, fit
from adk.hardware_probe import detect_system

for m in fit.fit_models(detect_system(), mirror.CATALOG):
    print(m.classification, m.model_name, "-", m.reason)

mirror.MirrorClient().download("gemma4-12b-Q4_K_M.gguf", dest="./models")
```

Tells you what your machine can actually run in plain language, then pulls it: resumable
(a 46 GB download that restarts from zero on a dropped connection is not usable),
rate-capped by default so it cannot saturate a home link, and size-verified on completion —
a truncated GGUF otherwise fails at load time with an error far from the cause.

### The model picker, off Windows

The dropdown at the top of GobboNet's UI is served by `fileserver.ps1` upstream. This pack
serves the same four endpoints from `models.py`, so the picker works on any OS:

```bash
adk gobbonet --setup-model          # installs llama.cpp + a GGUF that fits this machine
python -m adk.packs.gobbonet.server --ui ./GobboNet
```

GGUFs in `~/.aither/models` appear in the dropdown. Selecting one restarts llama.cpp on it
and the UI polls until it is ready.

Two details worth knowing, because both are how this class of thing usually breaks:

- **Ready means answering, not started.** A loading model accepts the socket long before it
  can answer a prompt. The swap reports `ready` only once a real request succeeds, so your
  first message does not hang with no explanation.
- **Sharded weights appear once.** `…-00001-of-00003.gguf` is listed; the other shards are
  not, because selecting one would load a fragment.

---

## What the pack adds behind the chat box

GobboNet speaks the OpenAI-compatible chat API, which is the seam: the pack
answers `/v1/chat/completions` by running adk's ReAct loop and streaming the
result back as ordinary assistant tokens. **The UI needs no changes** — it just
gets a much more capable model.

Behind it: 20 tool categories (code, file_io, git, graph, notebooks, persona,
python, secrets, shell, swarm, voice, web, workspace, …), graph-RAG retrieval,
agent notebooks, aeon, Strata, Lockbox, AitherShell, and the node/MCP surface.

```bash
adk gobbonet --setup-model    # install llama.cpp + a model sized to your machine
adk gobbonet --backend URL    # or point at llama-server / vLLM / LM Studio
adk gobbonet --plain          # raw model, no tool loop
```

Backends are discovered, not configured — llama.cpp, vLLM and LM Studio
all speak the same API.

### Its own knowledge ledger

The pack keeps an awgit oplog of what it learns and merges it into a prime log.
Git's model applied to knowledge: every agent works locally, publishes, and
merges, so `contributors(node)` can say **which agent** decided something —
a question a single shared log cannot answer. Conflicts are reported, never
auto-resolved.

Because awgit keys changes on stable symbol identity, moving a function does not
erase what the graph knew about it. A file-based indexer sees one file shrink
and another grow, discards the old node, and loses its history at the exact
moment that is most confusing.

### Reading a realm: the card and the journal

A realm engine can hand the pack two things, and the pack consumes both without the engine
knowing anything about it.

**The character card** — `GET /api/npc/:key/card` returns a character card of the
SillyTavern family plus, optionally, a lorebook built from the world gazetteer and the
chronicle. The fields the pack round-trips are exactly these, and `cards.py` carries a
worked fixture of the shape (`ENGINE_CARD_FIXTURE`, `ENGINE_LOREBOOK_FIXTURE`):

| field | kind | where it lands |
|---|---|---|
| `persona_id` | identity | kept verbatim; the key every avatar product joins on |
| `name` | identity | the scope the character's notes live at |
| `tags` | identity | kept verbatim (a list, and it comes back a list) |
| `rating` | identity | kept verbatim — a rating that vanishes is a content gate that opens |
| `description` | prose | notes only that character knows |
| `personality` | prose | notes only that character knows |
| `scenario` | prose | notes only that character knows |
| `first_mes` | prose | notes only that character knows |
| `mes_example` | prose | notes only that character knows |
| `character_book` / `startingLore` | lore | notes EVERYONE knows (the world scope) |

`card_to_memory(card, memory)` imports it and `memory_to_card(name, memory)` hands it back;
`canonical_card()` is the comparison form, and the round trip is byte-stable in that form.
Anything outside the table is reported in `dropped`, never silently carried or silently
lost — including `avatar`, which is the author's image and is never fetched or re-emitted.
Prose is stored with its surrounding whitespace stripped, which is why byte-stability is
promised over the canonical form rather than over the raw bytes.

Check it yourself:

```bash
python -m adk.packs.gobbonet.cards      # round-trips the engine's card; 0 pass, 1 broken, 2 could not run
```

**The journal** — a realm writes every event into `<dataDir>/realm/journal.jsonl`: one JSON
object per line, hash-chained, `hash = sha256(prev + canonical(row_without_hash))` where
canonical means sorted keys, no whitespace, non-ASCII literal. Point the pack at it with
`REALM_JOURNAL_PATH` and `campaign_recall` reads it beside the notes: notes are what the
table decided, journal rows are what the world recorded.

Rows of kind `converse`, `npc.act` and `chronicle` are indexed; everything else is
machinery and is skipped. A row's persona is read from its payload in this order —
`persona_id`, `npc`, `who`, `speaker`, `target`, then the row's `actor` — and its text from
`text`, `line`, `say`, `reply`, `summary`, `entry`, `action`. A `chronicle` row belongs to
the world whatever it names, so it reaches every character; a `converse` row belongs to one
persona and reaches nobody else.

Three promises, each one a test:

- **It never writes.** No repair, no re-chaining, no compaction. The realm owns the file.
- **A broken chain is refused, not cleaned.** An edited, truncated or reordered journal
  raises rather than indexing the part that still verifies — and a source that had already
  read a good journal drops what it had rather than serving it as current.
- **Personas do not cross.** A recall reads one persona's rows plus the world's, and a
  query matching another character's lines returns nothing rather than something plausible.

🚩 One number rule the engine side documents and the reader depends on: **a row must never
carry an integral float.** JSON has one number type, and a reward written as `1.0` on one
side and `1` on the other chains to two different hashes.

### Optional: linking to an account

Everything above runs with no account. If you *want* secrets on two machines,
session sync, or the Awconnect browser extension, that plane exists and is
strictly opt-in:

```bash
adk login              # browser device flow
adk secret sync        # bidirectional, vault-backed
adk deploy connect     # Awconnect browser extension
```

Nothing is initiated for you and nothing leaves the machine until you run one of
these. GobboNet's promise is that it runs on your machine; a pack that quietly
started syncing would take away the reason to use it.

## Wiring your own model and tools

The server takes an `Engine`. Every method may raise `NotConfigured`, which becomes a 503
**with a reason** — never an empty result. That distinction is deliberate: "not configured"
and "found nothing" must not look alike, or a broken feature impersonates a working one.

```python
from pathlib import Path
from adk.packs.gobbonet.server import Engine, serve

class MyEngine(Engine):
    def stream_chat(self, messages, **opts):
        for token in my_local_model(messages, **opts):
            yield token

    def embed(self, texts):
        return my_embedder(texts)

serve(Path("./GobboNet"), MyEngine(), port=11434).serve_forever()
```

A custom `Engine` replaces the built-in one entirely, so anything you do not implement
refuses honestly — nothing is faked, and nothing silently falls back to a guess. Use this
when you want your own runtime; use `adk gobbonet` when you want the agent loop above.

---

## Shipping your own app this way

GobboNet is a **pack**, and packs are how adk distributes an application. A pack is a
directory holding `brain_pack.yaml` (persona, features, UI labels, safety) and `agent.yaml`
(capabilities, panels, enabled domains), optionally with `skills/` and tool-pack manifests.

adk finds packs five ways, in priority order:

| # | source | how |
|---|---|---|
| 1 | `AGENT_BRAIN_PACK` | explicit path — always wins |
| 2 | current directory | a `brain_pack.yaml` where you are |
| 3 | entry points | `[project.entry-points."aither.brain_packs"]` in a pip package |
| 4 | `~/.aither/packs/<name>/` | drop a directory in, no packaging |
| 5 | bundled | packs shipped inside the adk wheel (this one) |

So a third party ships an app either by dropping a folder in `~/.aither/packs/`, or by
publishing a pip package that registers an entry point:

```toml
[project.entry-points."aither.brain_packs"]
myapp = "aither_pack_myapp:get_pack_dir"
```

Then `pip install aither-adk aither-pack-myapp` and the pack is discovered automatically.
`adk pack list` shows what is available; `list_available_packs()` is the same view in Python.

---

## Notes

- **Your model, your choice.** This pack neither selects nor bundles one.
- **`max_tokens: -1`** means "no limit" to several clients; forwarded literally it asks for
  minus-one tokens and yields an empty completion with a clean `[DONE]`, which reads as a
  broken model. The server drops it.
- **Small models are the target.** The pack's prompt assumes 1–8B and tells the agent to keep
  a re-derivable working set rather than a transcript, because the failure mode of a small
  model on a long task is confident drift.
- **Licensing.** GobboNet is MIT (Elodine / GoblinCorps). Cloned by you, unmodified by us.

---

sha256 `408e1942855981b49bd2f2c936a076823072df6e606eb0f0ae22069cda25dccc`  
Built from `v4.2.9` (adk 4.2.9). [All packs](../packs.md)
