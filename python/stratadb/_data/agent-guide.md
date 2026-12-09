# stratadb — Python SDK agent guide

Strata is an **embedded** multi-model database (like SQLite/DuckDB — in-process,
no server). One database exposes five primitives over one branch-aware,
time-travelling store: **key-value, JSON documents, vectors, an event log,
graphs** — plus **inference** (`db.ai`) on the same handle. This guide is the offline, Python-native
usage reference for the installed version; it is returned by
`stratadb.agents_guide()`.

Conventions in this guide: every snippet is real, runnable Python. Reads return
`None` on a miss (never raise); domain failures raise a typed
`stratadb.errors.StrataError` you match on `.code`, never on message text.

## Install & open

```python
import stratadb

db = stratadb.open("./app-data")     # durable (created if absent)
db.close()                            # close what you open (or use the context manager)
db = stratadb.open(cache=True)       # ephemeral, in-memory (nothing persists)
db.close()
db = stratadb.from_env()              # path from $STRATA_DB
db.close()
with stratadb.open(cache=True) as db:
    ...                                # context manager closes it

# Commit durability: "standard" (default) syncs at the next sync point — an
# unclean process death can lose the acknowledged tail; "always" syncs every
# commit before acknowledgement.
db = stratadb.open("./app-data", durability="always")
db.kv.put("k", "v").commit.durability   # "always" — what storage attested at ack
db.close()

# Storage memory budget (bytes, >= 1 MiB). Omitted: derived at open from host
# memory (25% of usable, capped at 8 GiB). Per open, not persisted — and it
# belongs to the handle that owns the store (see gotchas), so open it fresh.
db = stratadb.open("./app-data", memory_budget=256 * 1024 * 1024)
db.admin.info().memory_budget.source    # "explicit" (else "derived_from_host")
db.admin.info().memory_budget.total_bytes
db.close()
```

`stratadb.open()` never opens the current directory implicitly — pass a path, set
`STRATA_DB`, or use `cache=True`, or it raises `InvalidArgumentError`.

A durable database has **one owner process at a time**, but you are not limited
to one handle. On unix, `open()` defaults to `ipc="host"`: the first opener owns
the store and hosts a Unix-domain socket, and later opens — another handle in
the same process, or a whole separate process — transparently broker to that
owner over the socket. So a notebook, a web app's workers, and a one-off script
can all `stratadb.open("./app-data")` the same path and share one database; the
owner serializes every writer. `db.admin.ipc_status()` reports the topology
(`is_owner`, `hosting`, `owner_pid`). Within one process, still prefer sharing a
single handle across threads (it is concurrency-safe). Pass `ipc="off"` for a
raw exclusive open (a second open then raises `UnavailableError`); `ipc="client"`
brokers to an existing owner but never hosts. IPC is unix-only. The owner's
lifetime bounds its clients: when the owner handle closes, brokered handles
raise `UnavailableError` until they reopen (see gotchas).

## Key-value — `db.kv`

Keys and values are `str` (UTF-8) or `bytes`; reads return `bytes` or `None`.

```python
db.kv.put("greeting", "hello")
db.kv.get("greeting")                  # b'hello'
db.kv.get("absent")                    # None
db.kv.exists("greeting")               # True
db.kv.put_many({"a": "1", "b": "2"})
db.kv.get_many(["a", "b", "x"])        # [b'1', b'2', None]
db.kv.count()                          # int; count(prefix=...) to scope
db.kv.keys(prefix="user:").all()       # listing methods return a Page: iterate (auto-paginates) or .all()
for key in db.kv.iter_keys(prefix="user:"):   # plain iterator over keys
    ...
```

## JSON documents — `db.json`

```python
db.json.set("user:1", {"name": "Ada", "roles": ["admin"]})  # -> Record(.commit, .effect, .key)
db.json.set("user:1", "$.name", "Grace")          # a path writes one field; omit it for the document
db.json.get("user:1", "$.name")        # 'Ada'
db.json.get("user:1")                  # {'name': 'Ada', 'roles': ['admin']}  (bare value; None on miss)
db.json.exists("user:1")               # True
db.json.set_many({"a": {"x": 1}, "b": {"x": 2}})   # -> BatchResult(.status, .items)
```

## Vectors — `db.vectors`

```python
from stratadb import filters
db.vectors.create_collection("notes", dimension=3, metric="cosine")
db.vectors.upsert("notes", "n1", [0.1, 0.2, 0.3], metadata={"kind": "note"})
hits = db.vectors.query("notes", [0.1, 0.2, 0.3], k=5,
                        filter=filters.eq("kind", "note"))   # AND-of-equality; -> list[VectorMatch]
for h in hits:
    h.key, h.score, h.metadata         # VectorMatch(.key: str, .score: float, .metadata)
```

**Semantic search without embedding it yourself** (engine 1.2.2+): declare the
collection's model once and hand `text=` to `upsert`/`query` — the engine embeds
it. `db.ai.embed(...)` remains the explicit path when you want the vector.

```python
db.vectors.create_collection("docs", dimension=384, embedding_model="miniLM")
db.vectors.upsert("docs", "d1", text="a small domestic cat")   # embedded for you
db.vectors.query("docs", text="kitten", k=5)                   # and on the way in
db.vectors.set_embedding_model("docs", "miniLM")               # declare it after the fact
db.vectors.update_embedding("docs", "d1", text="a large domestic cat")  # re-embed, keep metadata
```

Pass a `vector` or `text=`, never both. `text=` on a collection with no declared
model raises `FailedPreconditionError`
(`failed_precondition.engine.embedding_model_missing`), and the embedding call
itself can raise any `inference.*` code — `db.ai.status()` reports up front
whether this build can run local models and which provider keys are present.

## Event log — `db.events` (append-only, hash-chained)

```python
db.events.append("signup", {"user": "ada"})   # -> Record(.commit, .effect, .event_type, .sequence)
db.events.len()                        # 1
ev = db.events.get(0)                  # -> EventVersionedData(.event, .timestamp, .version)
ev.event.event_type, ev.event.payload  # ('signup', {'user': 'ada'})
for e in db.events.range(start=0):     # ordered replay (a Page of EventVersionedData)
    ...
db.events.range(0, reverse=True, limit=5)  # the newest 5 — reverse walks the same
                                       # half-open [start, end) window, newest-first
db.events.verify_chain().valid         # True — integrity check
```

## Graph — `db.graphs`

```python
db.graphs.create("social")
db.graphs.add_node("social", "ada")
db.graphs.add_node("social", "grace")
db.graphs.add_edge("social", "ada", "follows", "grace")
db.graphs.list()                       # -> ['social']  (list[str] of graph names)
for n in db.graphs.neighbors("social", "ada"):   # each -> GraphNeighborHit
    n.node_id                          # 'grace' — the neighbor, in any direction
routes = db.graphs.analytics.sssp("social", "ada")   # engine 1.2.5+
routes.distances                       # cost per reachable node
routes.path_to("grace")                # ['ada', 'grace'] — the walk, or None
db.graphs.analytics.sssp("social", "ada", edge_types=["follows"])  # restrict the traversal
db.graphs.delete("social", force=True) # a graph holding data refuses without force
```

`db.vectors.delete_collection(name, force=True)` is the same gate for vectors
(`failed_precondition.engine.{graph,vector_collection}_not_empty` without it).
`db.graphs.meta(name).import_pending` says whether a multi-commit
`bulk_insert` started and never finished.

Use `n.node_id` for the neighbor: it is the other endpoint for both `direction="outgoing"`
and `direction="incoming"`. `n.dst` is the edge's dst, which for `direction="incoming"` is the
node you queried, not the neighbor — copying `.dst` verbatim gives the wrong node on incoming
traversal.

## Inference — `db.ai` (OpenAI-shaped; cloud + local)

Cloud specs are `openai:MODEL` / `anthropic:MODEL` / `google:MODEL`; a bare
`MODEL` (or `local:MODEL`) is a local GGUF. Cloud needs a key (below).

```python
r = db.ai.chat("Explain embeddings in one sentence.",
               model="openai:gpt-4o-mini", max_tokens=60)
r.content                              # the text

# Multi-turn: messages is a list of {"role","content"} dicts
db.ai.chat([{"role": "system", "content": "Be terse."},
            {"role": "user", "content": "hi"}], model="openai:gpt-4o-mini")

# Structured output (JSON Schema)
r = db.ai.chat("Capital of France and its population?",
               model="anthropic:claude-haiku-4-5-20251001",
               json_schema={"type": "object",
                            "properties": {"capital": {"type": "string"},
                                           "population": {"type": "integer"}},
                            "required": ["capital", "population"]})
# r.content is a JSON string matching the schema

# Tool / function calling
r = db.ai.chat("Weather in Paris?", model="google:gemini-2.5-flash",
               tools=[{"type": "function",
                       "function": {"name": "get_weather",
                                    "parameters": {"type": "object",
                                                   "properties": {"city": {"type": "string"}},
                                                   "required": ["city"]}}}],
               tool_choice="required")
r.tool_calls                           # [{'id':..,'function':{'name':'get_weather','arguments':'{"city":"Paris"}'}}]

# Embeddings
e = db.ai.embed(["hello", "world"], model="openai:text-embedding-3-small")
e.vectors                              # [[...], [...]];  e.vector for one input

# Reuse load params: db.ai.model(spec, **load_config)
qwen = db.ai.model("local:qwen3", n_ctx=8192)
qwen.chat("Summarize: ...")

db.ai.capability("openai:gpt-4o-mini") # supported features; no network call
```

### Provider API keys (bring your own — Strata ships none)

Resolution order is **environment variable, then the stored config**:

```bash
export OPENAI_API_KEY=sk-...           # or ANTHROPIC_API_KEY / GOOGLE_API_KEY
strata config set openai.api_key sk-...   # persisted (0600); env still wins
```

A cloud call with no key raises `FailedPreconditionError` with code
`inference.missing_api_key` and a message naming the env var and where to get a
key.

## Branches & time travel

Every write returns a receipt. `commit.version` and `commit.timestamp` are the
same small **logical** commit counter (not wall-clock time) — pass either to a
read's `as_of` to see that historical state:

```python
receipt = db.kv.put("k", "v1")         # -> Record; receipt.commit.version == receipt.commit.timestamp (a logical counter)
db.kv.put("k", "v2")
db.kv.get("k", as_of=receipt.commit.timestamp)   # b'v1' — as_of takes the logical commit value, not wall-clock µs

# The other clock: when it actually happened (engine 1.2.1+).
receipt.commit.committed_at                        # UTC epoch µs, or None for a commit written before 1.2.1
stratadb.to_datetime(receipt.commit.committed_at)  # -> aware UTC datetime; .astimezone() for local
db.kv.get("k", as_of_time=receipt.commit.committed_at)  # b'v1' — the commit at or before that instant
# as_of_time also takes a datetime, a date, or an ISO string ("2026-09-05 15:00"),
# but only reaches instants inside this branch's dated history — see the gotchas.
db.kv.get_many(["k", "absent"], as_of=receipt.commit.timestamp)  # [b'v1', None] — a batch pins every key to one position (engine 1.2.8+)
```

Every read that takes `as_of` also takes `as_of_time`; passing both raises
`InvalidArgumentError` (`invalid_argument.executor.as_of_conflict`). `history`
rows carry `committed_at` too.

```python

# fork() copies the source branch (copy-on-write); create() makes an EMPTY branch.
db.branches.fork("default", "feature")  # feature starts as a copy of default
db.branches.list()
feature = db.at(branch="feature")       # a scoped view; writes target the branch
feature.kv.put("k", "on-feature")       # diverges from default without touching it

# Bring it back: compare -> preview -> promote. Events and graphs are compare-only.
db.branches.diff("default", "feature").spaces        # per space + primitive: .added / .removed / .modified (A -> B)
db.branches.preview("feature", "default").conflicts  # [] here — default has not changed k since the fork
outcome = db.branches.merge("feature", "default")    # strict (default): one atomic commit; the source is untouched
outcome.applied, outcome.target_version              # what landed, and the target's new commit version
db.kv.get("k")                                       # b'on-feature'
```

Prefer `fork` when the new branch should start from existing data;
`db.branches.create(name)` makes an **empty** branch. Fork a point in history
with `db.branches.fork_at_version(source, name, receipt.commit.version)` or
`db.branches.fork_at_timestamp(source, name, receipt.commit.timestamp)`.
(`event.timestamp` is the event's own **occurrence** time in microseconds, the
axis `db.events.range_by_time(...)` walks — distinct from a commit's
`committed_at`, which every read's `as_of_time` addresses.)

`merge(source, target)` promotes the key-value, JSON, and vector changes the
source made since its fork point, as one commit, leaving the source unchanged;
event streams and graphs are **compared but never merged** (they are listed in
the outcome's `capabilities_unsupported`). `strategy="strict"` (the default)
raises `ConflictError` (`conflict.engine.promotion`) when both branches changed
the same entity differently and writes nothing; `strategy="source_wins"`
applies the source's value or tombstone per conflict and reports each
overwritten/deleted target entry in `.applied`/`.deleted`. Only branches that
share fork lineage can be merged — an empty `create()`d branch raises
`InvalidArgumentError` (`invalid_argument.engine.branch_point`). `preview` runs
the same three-way comparison read-only, so check its `.conflicts` first when
the outcome matters.

`db.spaces` manages product spaces (isolated namespaces); `db.at(space=...)`
scopes a view.

## StrataHub — `db.hub`, `stratadb.clone`

A StrataHub is a content-addressed dataset registry (the public one,
`https://hub.stratahub.io`, is the default). Browse it from any handle —
`db.hub` never touches the handle's own data — then clone what you want into a
new durable database:

```python
page = db.hub.list_datasets(tasks="classification", sort="downloads", limit=5)  # HubDatasetPage: .items, .total, .offset, .limit
[d.name for d in page.items]             # ['titanic', 'iris']
card = db.hub.get_dataset("titanic")     # HubDatasetCard: .readme, .license, .primitives, .size_bytes, .clone_command, ...
db.hub.list_refs("titanic").refs         # cloneable branches: .branch, .manifest_hash, .last_updated
db.hub.list_yanked().items               # the hub's takedown deny-list (since="2026-09-01T00:00:00Z" narrows it)
db.hub.info().max_dataset_size_bytes     # the hub's protocol version and limits

titanic = stratadb.clone("titanic", "./titanic",
                         progress=lambda e: print(e.stage.value, e.index, e.object_count))
titanic.json.get("passenger:1")["name"]  # a complete durable database at ./titanic
titanic.close()
```

`list_datasets` filters by `tasks`, `tags`, `primitives` (a string or a list;
any-of within a dimension, all dimensions must match), `license`, and
`size_min_bytes` / `size_max_bytes`; sorts by `"downloads"`, `"recent"`,
`"name"`, or `"size"`; and pages by offset (`limit` 1..200, `offset`) — stop
when `offset` reaches `.total`. Every method takes `hub_url=`; otherwise the hub
comes from `STRATA_HUB_URL`, then the project/global Strata config, then the
default. An unknown dataset raises `NotFoundError`
(`not_found.executor.hub_dataset`); a bad query, `InvalidArgumentError`
(`invalid_argument.executor.hub_filter` / `hub_since` / `hub_dataset`); an
unreachable hub, `UnavailableError` (`unavailable.executor.hub_transport`,
retryable). `clone(..., progress=)` receives one `stratadb.HubCloneProgress` per
event — `.stage` runs `resolved` → `manifest_fetched` → `object_fetched` (per
object: `.index` of `.object_count`, `.bytes`) → `importing` → `done`; the
callback cannot cancel the clone. Clone fails on a `dest` that exists and is
not empty (`failed_precondition.executor.hub_clone`), and on a dataset or
branch the hub does not have (`unavailable.executor.hub_transport` — browse
first).

## Errors

Every domain failure raises a `stratadb.errors.StrataError` subclass. Match on
the stable `.code` (`<class>.<area>.<detail>`), never on message text:

```python
from stratadb import errors
try:
    db.at(branch="ghost").kv.get("k")     # reading a nonexistent branch raises
except errors.NotFoundError as e:
    e.code           # "not_found.engine.branch"
    e.hint, e.ref    # actionable hint + a docs URL

errors.catalog()                          # the codes the SDK itself raises (13)
```

Two registries produce those codes: the engine's, which `strata agents errors`
publishes, and the SDK's own — the guards the engine never sees
(`invalid_argument.sdk.*`, `failed_precondition.sdk.*`, and
`invalid_argument.cli.no_database`). `errors.catalog()` is the second one, in
the same shape, and the wheel ships it as `sdk-errors.json`.

## Gotchas / known sharp edges

Exact failure modes worth recognizing up front (match on the `.code`, not the message):

- **Opening a durable database with stratadb 1.2.6+ upgrades its format, and
  older wheels then refuse it.** The SDK has no read-only open, so *any*
  `stratadb.open(path)` performs the upgrade — reading is enough. It is
  one-way: an older stratadb (or `strata` CLI) afterwards reports
  `unavailable.engine.persistence`, which reads as a retryable outage but is
  permanent. Upgrade every reader of a shared database together, and copy the
  directory first if you need a way back.
- **`as_of` and `as_of_time` do not clamp.** A point outside the branch's history
  raises `HistoryUnavailableError` at *both* ends, and since engine 1.2.8 the
  code names the end it missed: `history_unavailable.engine.after_latest_commit`
  — where `datetime.now()` lands, being past the newest commit — or
  `…before_first_commit`. Omit both clocks to read the latest state. A fork
  anchored outside the source's history (`fork_at_version`, `fork_at_timestamp`)
  gets the same two codes instead of forking the current state.
  `…undated_history` means the instant falls among commits with no recorded
  time (`committed_at is None`: written before engine 1.2.1, or lost to a
  crash) — address those with `as_of`. `…persistence_history`, which covered
  all of these before 1.2.8, now means history that was really pruned. Catch
  the class; read the code to pick the remedy. `after_latest_commit` reports
  `retryable=True` because a later commit can make the same point valid, which
  is no reason to loop on it.
- **`open()` needs an explicit target.** `stratadb.open()` with neither a path nor
  `cache=True` raises `InvalidArgumentError` (`invalid_argument.cli.no_database`) —
  Strata never opens the current directory implicitly. Pass a path, set `STRATA_DB`
  (`stratadb.from_env()`), or use `cache=True`.
- **A provider key from the config file is read at open.** Engine 1.2.2
  assembles provider settings when the database opens, so
  `strata config set openai.api_key ...` after `stratadb.open(...)` does not
  reach that handle — reopen. The `OPENAI_API_KEY`-style env vars are still
  read per call. `db.ai.status()` reports which providers this handle sees as
  `ready`, and where each key came from.
- **Cloud `db.ai.*` needs a provider key.** A keyless cloud call raises
  `FailedPreconditionError` (`inference.missing_api_key`), and the message names the
  env var — it's a setup issue, not a bug. Set `OPENAI_API_KEY` (or the provider's).
- **Embeddings need a key too.** `db.ai.embed(...)` is a cloud call; there is no
  bundled offline/keyless embedder yet. For keyless vector search, upsert literal
  vectors (`db.vectors.upsert(coll, key, [0.1, 0.2, ...])`), as `python -m stratadb.demo`
  does.
- **Durable opens share, they don't collide (unix).** By default (`ipc="host"`)
  a second `stratadb.open(path)` — another handle or another process — brokers to
  the first as the owner rather than raising; `db.admin.ipc_status()` shows who
  owns it. Opt out with `ipc="off"` for an exclusive open, where a second open
  raises `FailedPreconditionError` (`failed_precondition.engine.writer_lock`,
  engine 1.2.3 — it was `UnavailableError`/`unavailable.engine.persistence`
  before, which read as an outage rather than contention) until the owner
  closes. On non-unix platforms IPC is unavailable and durable opens are always
  exclusive (`ipc="host"/"client"` raise `InvalidArgumentError`).
- **Default durability is `"standard"`, not fsync-per-commit.** A commit
  acknowledged with `receipt.commit.durability == "standard"` becomes durable at
  the *next sync point* (close, buffer threshold, rotation) — a crash/SIGKILL
  before then loses the acknowledged tail. Open with
  `stratadb.open(path, durability="always")` when every acknowledgement must
  survive process death; then receipts report `"always"`.
- **Keep the owner alive.** When the owner handle closes — `close()`, its last
  reference dropped, process exit — every handle that brokered to it raises
  `UnavailableError` (`unavailable.executor.ipc_transport`, retryable; the hint
  says to reopen). A fresh `stratadb.open(path)` recovers as the new owner. Share
  one handle across threads rather than reopening, and never rebind the only
  reference to the owner while clients depend on it.
- **`memory_budget=` belongs to the owner.** It sizes storage for the handle
  that owns the store on this open; a handle that brokers to an existing owner
  (the `ipc="host"` default on a busy path) inherits the owner's budget and its
  own `memory_budget=` is ignored — check `db.admin.info().memory_budget`.
  Budgets below 1 MiB raise `InvalidArgumentError`
  (`invalid_argument.engine.persistence`); `cache=True` takes no budget.
- **A strict merge that conflicts changes nothing.** `db.branches.merge()`
  raises `ConflictError` (`conflict.engine.promotion`, `after_state_change` —
  worth retrying once the source is resolved, never as a blind loop) if any
  entity diverged on both branches since the fork point, and applies *none* of
  the changes — not even the clean ones. Resolve on the source and retry, or
  pass `strategy="source_wins"` deliberately. Events and graphs never merge
  (compare-only), and a branch made with `create()` has no fork lineage to
  merge along (`invalid_argument.engine.branch_point`).
- **A closed handle raises typed errors.** Any call after `db.close()` raises
  `FailedPreconditionError` (`failed_precondition.sdk.handle_closed`); `close()`
  itself is idempotent.
- **`db.state` was removed in V1.** Accessing it raises `UnsupportedError`
  (`unsupported.sdk.state_removed`) — use `db.kv` for keyed values or `db.json` for
  structured documents.

## Admin & Arrow — `db.admin`, `db.arrow`

`db.admin` reads control-plane facts (never writes): `db.admin.ping()`
(liveness), `db.admin.info()` (identity + catalog summary), plus
`db.admin.health()`, `db.admin.metrics()`, `db.admin.describe()`, and
`db.admin.config()`. `db.admin.ipc_status()` reports the multi-process topology
— `.is_owner`, `.hosting`, `.owner_pid`, `.socket_path`, `.client_count` (see
Install & open for `ipc=`); `db.admin.ipc_stop()` stops hosting the broker
socket (`.stopped`) while the store stays usable in-process.

`db.arrow` bulk-moves a primitive to and from an Arrow/Parquet file. `target`
is one of `kv`, `json`, `vector`, `graph`, or `event` — vector imports take
`collection=`, graph imports take `graph=`, and event imports re-derive the log
(sequence/timestamp/hash are reassigned):

```python
db.arrow.export("kv", "backup.parquet")                  # a primitive -> Arrow file
db.arrow.import_("kv", "backup.parquet")                 # Arrow file -> primitive (note the trailing _)
db.arrow.export("graph", "g.parquet", graph="social")    # graph and event targets too
db.arrow.import_("graph", "g.parquet", graph="social")
```

## Escape hatch & introspection

```python
db.execute({"type": "kv_scan", "limit": 10})   # raw command wire -> {"type","data"}
stratadb.command_index()               # full offline command catalog (ids, kinds, docs)
stratadb.agents_guide()                # this guide
stratadb.demo()                        # a runnable, zero-setup tour (or: python -m stratadb.demo)
stratadb.init("path/to/repo")          # scaffold the strata-python skill + AGENTS.md into a repo
stratadb.__version__                   # the SDK version (engine version: db.admin.ping().version)
```

`db.execute(...)` is the permanent, lossless escape hatch to the full command
surface (the same wire the CLI and MCP server speak); the typed namespaces above
build on it.
