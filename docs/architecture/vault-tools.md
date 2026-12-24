# Vault tools: writes, reads, section addressing, size caps

> Read before touching any note or file tool — this is the destructive-write surface.

## In short: decisions not to undo

- **A change to the heading scan, or to where a section's body begins, bumps
  `CHUNKING_VERSION`.** Otherwise every stored section number silently names
  the wrong section. See "Section addressing" below.
- Vault mounted read-write at /obsidian in container
- **A published file's permissions come from a rule, never a fixed mode**
  (#447; owner, in his words: "keep a note's existing permissions on edit").
  Every write publishes a new inode staged at 0600, so `vault_fs.apply_plan`
  writes the plan onto it before the one payload `fsync`. **Edit** (a
  regular file is replaced): its bits (`0o777`), POSIX access ACL and gid.
  **Create**: what `open(O_CREAT, 0o666)` gets in the destination folder
  (its default ACL, umask not applied; else `0o666 & ~umask`), computed for
  uploads although they stage in `.transfer-tmp`. A gid the server cannot
  set (`EPERM`/`EINVAL`) moves the owning group's permissions to a named
  group entry, never broader; any other failure is `PermissionsNotApplied`
  → `io_failure` / pre-publication 500, nothing published; no fallback to
  the other rule, no uid `fchown`. A named staged copy carries those
  permissions from then on, so its bytes are compared with the payload
  after the `fsync` (`_require_staged_bytes`; a difference is
  `concurrent_write`; a refused read-back skips that comparison only for a copy whose applied mode gives the owner no read, else refuses the write). The overwrite branch re-captures before
  the `expected=` comparison (a difference is `concurrent_write`), so the
  compare-to-rename window is unchanged. New folders get `mkdirat` 0o777
  only under a default ACL, else 0o755; `.transfer-tmp` stays 0700. See
  "Published file
  permissions (#447)" below.
- Read responses are capped in characters (`MAX_READ_RESPONSE_CHARS`, default
  40,000) independently of the byte caps on disk I/O — see "Three kinds of size cap"
  in this note. Tool output is model
  input; the server must bound it.
- **Every tool publishes a `title` and all four `ToolAnnotations` hints
  explicitly** (#343). Nineteen read tools are read-only/idempotent/closed;
  the destructive set is the write-bucket set minus `create_note` and
  `add_task` (#428: inserts one line, removes no byte) plus
  `request_upload` (its `overwrite=True` link overwrites on redemption);
  `import_from_url` alone is open-world. **Hints, not enforcement** — nothing
  server-side reads them; `_tracked` and `_require_write` enforce as before.
  `FastMCP(instructions=SERVER_INSTRUCTIONS)` is ≤ 2,000 characters with a
  ≤ 512-character lead that states the round trip *with its conditions* and
  `expected_hash` as optional. No description exceeds 4,000 characters on the
  wire (the raw docstring is what ships); the four long ones lead with their
  contract and the reasoning moved to the vault-tools note. See
  "Tool metadata" below.
  **`tools/list` is scoped by the presented credential** (#358): an OAuth
  grant without `readwrite` lists 20 — the full list minus
  `tool_permissions.WRITE_REQUIRED_TOOLS` (thirteen names), the one literal that also drives
  `_tracked`'s body-boundary write gate (after quota, so spend is unchanged);
  API keys of either permission, `readwrite` grants, sandbox and in-process
  callers list 33, byte-identical to `tests/fixtures/tools_list_full_v3.json`
  (the oracle since #430 — regenerate only deliberately; `tools_list_full_v2.json`
  stays the 1.3 record, derived from v3 by a test, and `tools_list_full_v1.json`
  the 1.0 freeze record, derived from v2). The seam is the
  public `list_tools()` override (survives SDK 2.x); no setting, no
  `list_changed`, instructions unfiltered.
- **Task writes address a line by `path` + id, re-derived from the bytes
  being replaced** (#428, migration 039, extraction version 5). The id is
  `sha256("omcp-task-v1\0" + uncut text)[:12]` (status, indent, marker and
  quote prefix excluded), suffixed `.<i>of<n>` when identical lines share a
  key; `note_tasks.task_key` / `key_ordinal` / `key_count` store it. Every
  write re-reads the note, re-derives every id (`tasks_from_note_text`, the
  one definition the pass and refresh share), plans, **verifies** (every other
  line and task unchanged, no line changes owner by the **uncapped**
  continuation block, tags conserved) and publishes with
  `write_file_at(expected=existing_bytes)`; no index line number is ever
  trusted. **A suffixed id always needs `expected_hash`** (every mode); in
  required mode a bare id satisfies it and `add_task` is exempt. No hash →
  up to 3 attempts on an in-call conflict, then `concurrent_write`; it
  narrows nothing about the declared `expected=`→rename window. **Minimal
  edits**: only the changed field's characters move, never the plugin's
  whole-line rebuild; ambiguity (duplicated or stranded fields, inline code
  in the run) is `task_malformed`, never a pick. **Recurrence is a closed
  grammar** (`task_recurrence.py`, stdlib only, no rrule port); anything
  else is `recurrence_unsupported`, and nothing completes without its next
  occurrence. **The write-time refresh** (`task_index.refresh_note_tasks`)
  rewrites only that note's task rows from the *published* bytes, derived
  before its transaction, under the note's row lock with a 2 s
  `lock_timeout` and a byte re-check (`superseded`) — **no generation lock,
  ever**; `tasks_source_hash` / `tasks_refreshed_at` mark task-dirty rows,
  which the pass never stat-shortcuts (R3) and keeps only when refreshed at
  or after its `scan_started_at` (R4), so every row converges and none is
  stuck. A refresh that cannot run leaves the write standing:
  `index: may lag (<code>)`. Since #432 `edit_note`, `set_frontmatter`
  and every `write_file` to a note path also attempt the refresh, after
  their change-feed event, only when the replaced or published bytes may
  hold a checkbox (`tasks.may_hold_tasks`, a superset of the extractor),
  and silently: their output is unchanged, and a refresh that cannot run
  leaves the rows to the next pass. `delete_note` always clears the deleted
  note's task rows (absence form, never over a recreated file).
  `create_note`, imports, uploads and `move_note`'s link rewrites wait for
  the pass (task-refresh-on-write L1/L4). Settings
  are per owner scope in `task_settings` (durable, `UNIQUE NULLS NOT
  DISTINCT`, NULL fields → `TASKS_*` env defaults); an invalid
  `TASKS_DEFAULT_TIMEZONE` (or, since #434, `TASKS_RULE`,
  `TASKS_RULE_TAGS`, `TASKS_GLOBAL_FILTER`) refuses boot, init container
  included. 032 skips
  exactly 039's marked units by an allow-list a future `note_tasks` revision
  must extend on purpose. See
  "Task tools (#428)" below, and [indexing and embeddings](indexing-and-embeddings.md).
- **A checkbox is not a task; the task rule says which are** (#434,
  migration 040). Per owner scope: `all` (every checkbox — **the default,
  byte-identical to v1.3.0**, cursors included), `fields` (a date,
  priority or recurrence field, or a task tag matched like `tags=`) or
  `filter` (case-sensitive `strpos` of the stored text, the plugin's
  global filter; reverses #428 L12). Evaluated at query time from indexed
  columns in **one place**, `task_rule.rule_clause` composed into
  `task_query.scope_clause` (listing, counts, agenda, `duplicate_scan`);
  `scope="all"` lifts it. Rows cut at 1,000 text characters or 64 tags
  are **kept and counted** (`kept though unsure`), never hidden; an
  unevaluable stored rule is `all`, stated on the rule line (≤ 320) with
  `excluded by rule` and `pass scope="all"…`. Inherited from
  `TASKS_RULE` / `TASKS_RULE_TAGS` / `TASKS_GLOBAL_FILTER` as one unit;
  invalid values (or `filter` without text) refuse boot, init container
  included. The filter text is validated (no backtick, field emoji,
  comment marker, leading structure) because `add_task` **prepends** it,
  and the combined description is structure-checked again before any
  dry run or publish. The rule never blocks a write; `add_task` /
  `update_task` state a non-task. The cursor digest carries the rule only
  when one applies. 039 skips exactly 040's marked units (its own
  allow-list). See
  "The task rule (#434)" below.
- **`move_task` writes the destination first and the source only after
  re-checking it** (#430, no migration). It moves one **top-level, unquoted**
  task with its whole continuation block, byte for byte (only line endings
  follow the destination); a nested or callout task, a block holding a
  quote, fence or heading line, or a quoted destination anchor is
  `task_malformed` (the smaller first version, Q0; re-framing is the
  documented next step in the change's design). The destination insert is
  published first; the source removal is one confirmed publication whose
  synchronous callback re-reads the destination and requires the moved
  lines at their position (`destination_still_holds`) with no `await`
  before the source write. Every stop after the destination publication is
  `task_move_incomplete` (partial, never `nothing_written`; sentinel
  `destination_path` / `source_id` / `destination_id` / `reason`) whose
  `destination:` / `source:` lines state **only what was verified** and whose
  `complete with:` names the exact call. An identical destination copy is
  `duplicate_task`, never proof of an earlier move; only an explicit
  `resume=true` (exactly one byte-identical copy, else `resume_unmatched`)
  removes the source copy — never automatic. Each note keeps its own
  permissions (#447 edit rule; `PermissionsNotApplied` is a nothing-written
  `io_failure` at the destination, `permissions_not_applied` at the source).
  Two refreshes per move, never two row locks at once; one write token.
  **L17**: an outside save of an older destination between the re-check and
  the source rename (or after the move) can still lose the task — stated,
  not solved. See
  "Moving a
  task (#430)" below.

## The tool list

33 tools, all registered in `src/mcp_server/server.py` and all wrapped by
`_tracked`, which resolves the caller's vault root *before* the tool body runs
— that decorator is the whole enforcement of "this user has no vault"
([vault roots and tenancy](vault-roots-and-tenancy.md)).
Every registration carries `title=` and `annotations=` (one of four shared
`ToolAnnotations` shapes); `tests/test_issue_343_tool_metadata.py` fails on a
registration without them, on a description over 4,000 characters, and on a
destructive set that drifts from the write bucket.

A read-only OAuth grant **sees 20 of the 33** (#358): `tools/list` omits the
thirteen names in `src/mcp_server/tool_permissions.py`'s `WRITE_REQUIRED_TOOLS`
(the twelve-tool write bucket plus `request_upload`). That same literal drives the write
gate `_tracked` runs at the body boundary, so the list and enforcement cannot
drift; a hidden tool called by name is refused `permission_denied` as before.
API keys and `readwrite` grants see all 33. See
this note, "Who sees which tools (#358)".

**Search and read** — `keyword_search`, `semantic_search`, `hybrid_search`
(RRF of the two, for a query that is neither clearly an identifier nor a
paraphrase; it and `semantic_search` take the optional `rerank` argument,
#367), `read_note`, `list_notes`, `get_tags`, `get_recent`, `get_vault_guide`, `get_changes`
(the change feed, after an `ev:<seq>` cursor or a UTC date; `by` =
`any | me | agents | human`), and `list_tasks` / `task_agenda` (see **Tasks** below).

**Graph**
- `get_backlinks(path, limit)` — notes that link TO `path` (resolved links only).
- `get_links(path)` — outgoing links from `path`, both resolved and dangling.
- `get_neighborhood(path, depth=1, limit=50)` — undirected BFS over the resolved-link graph; capped at `depth ≤ 5` and `limit ≤ 200`.
- `find_related(path, limit=10)` — semantic neighbors via averaged chunk embeddings; pgvector cosine distance, deduped per note.
- `find_orphans(folder, limit)` — notes with no incoming or outgoing resolved links; vault-hygiene tool.

Link extraction lives in `src/services/links.py`. The extractor strips fenced/inline code before regex matching for `[[wikilink]]`, `![[embed]]`, and `[md](path.md)` forms. Targets are resolved at index time and stored in `note_links`. On startup, if `note_links` is empty the indexer runs a one-shot backfill across all notes (logged with progress and surfaced on the dashboard).

**Write** — `create_note`, `edit_note`, `move_note`, `delete_note`,
`set_frontmatter`. Markdown only, all publishing through
`vault._atomic_write_at` against a descriptor opened at validation. The
destructive-write surface: read
this note first.

**Raw files (non-markdown)** — `read_file`, `write_file`, `list_files`,
`delete_file`. Pure byte transport, same traversal and dot-dir guards, no
indexing.

**Tasks** (optional; plain `- [ ]` checkboxes work, Tasks-plugin emoji
fields optional) — `list_tasks` and `task_agenda` read `note_tasks`, never a
file; `complete_task`, `update_task` (both `path` + task id) and `add_task`
write one line, and `move_task` (`path` + task id + `to_path`, #430) moves
one top-level task with its block to another note or section, destination
first (all four: write bucket, `write` class, `WRITE_REQUIRED_TOOLS`).
Default listings and `add_task`'s index-side duplicate check apply the
caller's task rule (#434: `all` | `fields` | `filter`, panel Tasks card or
`TASKS_RULE*` / `TASKS_GLOBAL_FILTER`); `scope="all"` lists every checkbox.
`list_tasks` is registered after the first 25 (then `get_changes`, then
`hybrid_search`), so those keep the 5a391ca fixture's order; the four #428
tools follow `hybrid_search` in the order `task_agenda`, `complete_task`,
`update_task`, `add_task`, so the first 28 keep theirs, and `move_task`
follows `add_task` (the rest are in
`tools_list_schema_additions.json`; the deliberately amended filter-tool
schemas are in `tools_list_schema_amendments.json`).

**Transfer** — `request_upload`, `check_upload`, `request_download`,
`import_from_url`, plus the public `/transfer/*` routes. A capability pins
everything it may do at mint time; see
[file transfer](file-transfer.md).

## Unknown arguments are refused (#295)

FastMCP 1.29 builds each tool's argument model on `ArgModelBase`, which sets no
`extra`, so pydantic's default `ignore` dropped any argument a tool does not
declare — silently. `keyword_search(folders="Projects/")` (for `folder=`)
returned unfiltered results that the calling agent believed were filtered: the
silently-wrong-results failure this product ranks alongside destructive
writes. A wrong *type* on a declared argument was always refused; only extra
names passed.

`_forbid_unknown_arguments` in `src/mcp_server/server.py` runs once, after the
last `@mcp.tool()`, over every registered tool: it swaps
`fn_metadata.arg_model` for a same-named subclass carrying `extra="forbid"`
(other config inherited) and sets `additionalProperties: false` on the
published `parameters`. A tool added later is covered without opting in. The
refusal is the SDK's own validation error — a tool error naming each extra
argument, raised before `_tracked`, so like a type error it charges no bucket
or quota and writes no `usage_logs` row, and carries no `MCP-REFUSAL` line.
`MCP_REJECT_UNKNOWN_ARGUMENTS=false` is the rollback (ignore behaviour and
unmodified schemas, WARNING at every HTTP server start). The mechanism reaches into SDK
internals (`_tool_manager`, `Tool.fn_metadata.arg_model`, `Tool.parameters`);
`tests/test_issue_295_unknown_arguments.py` pins them, so an SDK upgrade that
moves them fails the suite instead of silently reverting to ignore.

## Tool metadata: titles, annotations and server instructions (#343)

Every `@mcp.tool()` in `src/mcp_server/server.py` carries `title=` and
`annotations=`, one of four shared `ToolAnnotations` constants with **all four
hints set explicitly** — an absent hint is read by clients as the protocol's
worst case (not read-only, destructive, open-world), which is how a
`keyword_search` came to prompt like a `delete_note`.

| shape | readOnly | destructive | idempotent | openWorld | tools |
| --- | --- | --- | --- | --- | --- |
| `_READ_ONLY` | true | false | true | false | `keyword_search`, `semantic_search`, `read_note`, `list_notes`, `get_tags`, `get_recent`, `get_vault_guide`, `read_file`, `list_files`, `get_backlinks`, `get_links`, `get_neighborhood`, `find_related`, `find_orphans`, `check_upload`, `list_tasks` (#350), `get_changes` (#351), `hybrid_search` (#354), `task_agenda` (#428) |
| `_ADDITIVE` | false | false | false | false | `create_note` (no-clobber), `request_download` (mints a capability, destroys nothing), `add_task` (#428: inserts one line, removes no byte) |
| `_DESTRUCTIVE` | false | true | false | false | `edit_note`, `move_note`, `delete_note`, `set_frontmatter`, `write_file`, `delete_file`, `request_upload`, `complete_task` and `update_task` (#428), `move_task` (#430: removes lines from its source note) |
| `_DESTRUCTIVE_OPEN_WORLD` | false | true | false | true | `import_from_url` |

**Annotations are hints; `_tracked` enforces.** Nothing server-side reads them.
`_tracked` resolves the vault root and runs every admission gate before a body
runs, and `_require_write` refuses a read-only credential inside every write
body, exactly as before. A client that ignores the hints loses convenience
(read-only tools auto-approved and, in Claude Code, run in parallel;
destructive ones prompting) and nothing else. The MCP spec tells clients to
treat annotations as untrusted unless the server is trusted.

**The classification is derived, not listed.** With `W` the write-bucket set
(`_tracked(write_class=True)`, twelve tools since #430, equal to the `write`
class of `concurrency.TOOL_CLASSES`):

- destructive = `(W − {create_note, add_task}) ∪ {request_upload}` —
  `create_note` only ever adds a file, and `add_task` (#428) only ever inserts
  a line (its plan is verified to change no pre-existing line); `request_upload(overwrite=True)` mints a capability that
  overwrites an existing file when a person redeems it, and the tool call is
  what authorises that (owner decision, 2026-10-28);
- not read-only = `W ∪ {request_upload, request_download}`;
- open-world = `{import_from_url}`, the only tool whose arguments name
  something outside the vault that the server then goes and fetches.
  `semantic_search` — and `hybrid_search` (#354), which makes the same
  provider round trip — stays closed-world although the embedding provider
  may be a remote API (L5): the provider is deployment infrastructure under the
  operator's control, configured once in `.env`, not an open-world dependency
  the agent chooses per call — the tool's domain of interaction is the vault.
  The optional reranker behind both tools' `rerank=true` (#367) is treated
  the same way, so their annotations do not change;
- idempotent = read-only. `delete_*` and `set_frontmatter` arguably qualify,
  but a wrong `true` lets a client re-run a write silently while a wrong
  `false` costs one confirmation, so the hint is set in the safe direction.

`tests/test_issue_343_tool_metadata.py` asserts all four equalities against
`tools.production_write_bucket_tools()`, which enumerates the `_tracked`
wrappers that are attributes of `src.mcp_server.tools` with that module as
their `__module__`. It is deliberately **not** a set the decorator appends to:
`tests/test_concurrency_provenance.py` and `tests/test_mcp_rate_limits.py`
decorate probes with `_tracked(write_class=True)` at import, so such a set
would depend on collection order. The test decorates both kinds of probe
itself and asserts the derived set does not move.

Hints are per tool, not per call: `edit_note(dry_run=True)` and
`write_file(overwrite=False)` are "destructive" because the tool is. A
`.trash/` undo path does not make a delete non-destructive.

**Server instructions.** `FastMCP(instructions=SERVER_INSTRUCTIONS)`, one
constant in `server.py`, ≤ 2,000 characters, its first paragraph ≤ 512 because
some clients load only tool names and this text at session start. Every
sentence must be true of the server (#131): the read→write round trip is
stated with its conditions (whole-note `content` only from a complete read
with `offset=0` and `truncated=false`; a section's `content` only back to the
same `section=`; finish a truncated read first) and `expected_hash` as
*optional* stale-read protection — an unqualified "pass `content` back" after
a truncated read replaces the note with the fragment, and nothing refuses that
unless the caller supplied a hash. `get_vault_guide` is described, not ordered
(the vault-guide spec's neutral-framing rule covers the instructions too).
Nothing may depend on a client having read them: claude.ai is reported to drop
server instructions.

**Descriptions are capped at 4,000 characters on the wire, and the wire
string is the raw docstring.** `Tool.from_function` publishes
`description or fn.__doc__ or ""` — no `inspect.cleandoc` — so indentation
counts, and every length in the test is measured on `tool.description` from
the registry. Claude Code cuts an upfront description at 4,096; before #343
`edit_note` was 10,458 raw and its `expected_hash` / `MCP-REFUSAL` contract was
beyond the cut. `edit_note`, `read_note`, `move_note` and `set_frontmatter`
were restructured so the first 1,500 characters carry the contract (every
argument, the `readwrite` precondition, `expected_hash`, the `MCP-REFUSAL`
line; for `move_note` also the residual that it is compared at preflight and
the rename pins inode identity without re-comparing bytes), and the reasoning
they used to carry lives in this note: the frontmatter round-trip examples
("Frontmatter is preserved unless the caller says otherwise"), the fence
grammar ("The fence grammar every consumer shares"), the positional-ordinal
argument for why a `section=` write binds the whole file ("Write
preconditions"), `move_note`'s link forms and preflight bounds ("Write tools"),
and the per-field response budgets ("Three kinds of size cap"). Every sentence
an earlier change pinned in those docstrings — #128, #140, #149, #150, #205 —
is still there; their tests ran unmodified. The `tools.py` implementation
docstrings are not on the wire and were not shortened.

Two statements were corrected in review rather than merely shortened, and the
test asserts them as clauses, not tokens: "every refusal ends with one
`MCP-REFUSAL` line" is true only of refusals the server raises — an
undeclared or mistyped argument is rejected by protocol validation before
`_tracked` and carries no such line (#295) — so the five descriptions that make
the statement (`edit_note`, `move_note`, `set_frontmatter`, and the otherwise
untouched `create_note` and `delete_note`) now say so; and "`expected_hash` is
optional" is a default, because `WRITE_PRECONDITION_REQUIRED=true` refuses an
omitted hash with `precondition_required`.

### Who sees which tools (#358)

`tools/list` follows the authorization presented on the request, which the MCP
2026-07-28 tools page permits in so many words: the set "**MUST NOT** vary
per-connection or as a side effect of other requests on the connection. The
set **MAY** vary by the authorization presented on the request — for example,
returning only the tools the caller's granted scopes permit".

| Request | `tools/list` |
| --- | --- |
| OAuth grant whose scope lacks `readwrite` | **20** — the full list minus the thirteen write-required tools (19 before #428) |
| OAuth grant with `readwrite`, API key (`read` or `readwrite`) | 33 (28 before #428, 32 before #430), byte-identical to `tools_list_full_v3.json` |
| `MCP_SANDBOX_MODE`, stdio, in-process (no principal) | 33 |
| No credential | never reaches the handler: the middleware answers 401 |

Read-only **API keys** keep the full list by owner decision (2026-10-31): a
key's permission is set and shown by its owner in the panel, and keeping it
full leaves every script and registry byte-identical (L1).

**One registry, two consumers.** `WRITE_REQUIRED_TOOLS` in
`src/mcp_server/tool_permissions.py` is a `frozenset` literal of thirteen names:
`create_note`, `edit_note`, `move_note`, `delete_note`, `set_frontmatter`,
`write_file`, `delete_file`, `import_from_url`, `request_upload`, since
#428 `complete_task`, `update_task`, `add_task`, and since #430 `move_task`. It drives

- **the gate**: `_tracked` calls `_require_write()` for a member at the *body
  boundary* — after every admission gate (rate buckets, vault root, argument
  caps, concurrency, quota), exactly where the body would start — and returns
  its refusal without running the body. Tokens and the quota slot are spent as
  before, because the body used to refuse as its first act; the marker, the
  `tool_write_refused` event and the outcome are `_require_write`'s own. The
  in-body `_require_write()` calls and `_mint_preflight(need_write=True)` stay
  as defence in depth;
- **the list**: `_ScopedFastMCP.list_tools()` (`server.py`) drops the members
  for a filtered principal, reading `current_principal` and the same
  `current_permission` `_require_write` reads.

A first draft stamped the hidden set on the `_tracked` wrapper; Codex's spec
review showed that was metadata enforcement never consumed, agreeing with the
refusals only because a test said so. The registry is the enforcement source
now, and it must equal the write bucket plus `request_upload` (whose write
charge is taken at `PUT /transfer/upload` redemption) and the destructive set
plus `create_note` and `add_task`. `check_upload` and `request_download` stay listed: neither
refuses a read-only caller.

**The one behaviour difference at call time (L5).** `write_file` and
`delete_file` refused some calls before their in-body permission check:
`expected_hash` syntax (`malformed_precondition`, both tools) and, for
`write_file(overwrite=false)` with a well-formed hash, `no_incumbent`. For a
read-only caller **any** such pre-permission refusal is now
`permission_denied`; a `readwrite` caller's refusals are unchanged (owner
decision, 2026-10-31, after the verifier and adversarial Codex both found the
`no_incumbent` case). The safer order — nothing about the
arguments is disclosed to a caller who may not write.

**The seam survives SDK 2.x.** The override is the public `list_tools()`, which
1.30's `FastMCP._setup_handlers` registers as the handler and 2.x's
`MCPServer._handle_list_tools` awaits. `tool_permissions.py` imports nothing
from `mcp`, directly or transitively, even when invoked (a clean-subprocess
test). For #365: the 2026-07-28 `cacheScope` of `tools/list` must stay
`"private"` (2.x's default) because the list varies by credential, and any
future pagination must page the filtered list. Today the result is complete,
with no `nextCursor`, and a `cursor` is ignored.

**The 1.30 tool cache.** The SDK keeps one process-wide `_tool_cache`, which a
plain-list `tools/list` result clears and refills — so after a filtered list it
holds 20 entries. Every cache miss refreshes under the *calling* request's
credential, so a `readwrite` call still finds and output-validates its tool; a
read-only call of a hidden tool after a filtered list logs the SDK's "not
listed, no validation will be performed" WARNING and skips output validation
of a refusal that would have passed it (L3). The code never touches the cache.

**Not filtered**: `instructions` (L2 — a read-only grant reads a lead naming
`create_note`/`edit_note`), descriptions, schemas, annotations. No
`notifications/tools/list_changed` and `listChanged: false`: the list depends
on the credential, not on time, so after a panel scope change a client sees the
new list when it next lists (reconnect; L4). `tools/list` writes no usage row.
No setting.

**Fixtures.** `tests/fixtures/tools_list_full_v1.json` is the complete
pre-change `tools/list` result for an API key — every field of all 28 tools —
captured over HTTP before the code changed. It is the 1.0 freeze fixture and is
kept as that record. Since #430 the byte-identity oracle is
`tests/fixtures/tools_list_full_v3.json` (33 tools): the full list is asserted
byte-identical to it (canonical JSON) for a `read` key, a `readwrite` key and a
`readwrite` grant. `tools_list_full_v2.json` (32 tools, the #428 oracle) is
kept unedited as the 1.3 record, and a test derives it from v3 — v3 minus
`move_task` equals v2 byte for byte (owner decision Q9). A second test derives
v1 from v2 — v2 minus the four task tools equals v1 except for `list_tasks`'s
description and its added optional properties. A change that alters the published surface regenerates the oracle
deliberately and says so in its spec.
`tests/fixtures/tools_list_readonly_oauth.json` pins the 20 names in order.
`tests/test_issue_358_scoped_tools_list.py` also races, through one barrier,
a read-only list, an API-key list, a `readwrite` list and two hidden-tool calls
(50 rounds per cache ordering, plus an injected suspension), each checked
against its own credential.

## Write tools
Returned body refusals carry a pure `BodyOutcome` and an authoritative final
`MCP-REFUSAL` line (#263). `_tracked` classifies only the terminal typed value;
a note containing the same text is still content. `read_note` carries its
outcome privately, outside the public schema, reserving the complete sentinel
within the error budget before truncating sanitized prose. Helpers composing
an explanation use the outcome's original prose to preserve one generated
sentinel and its metadata. Successful empty reads and no-op writes stay
unchanged. Partial moves retain published-path/hash rules and omit
`nothing_written`; a compound failure can retain `concurrent_write` for the
caller while a later publication refusal keeps usage-marker precedence.
See [usage attribution](usage-attribution.md) for the post-body register.

- `create_note(path, content, expected_hash=None)` — create a new note (atomic write). `expected_hash` is accepted and always refused as `no_incumbent` — see "Write preconditions" below.
- `edit_note(path, content, append=False, operation=None, find=None, section=None, replace_all=False, dry_run=False, replace_frontmatter=False, expected_hash=None)` — four mutually exclusive modes (full-replace, append, find/replace, section). `dry_run` returns a unified diff without writing; `replace_all` lifts the single-match guard for `find`. Section mode matches ATX headings only and supports `Parent/Child` path-style and `#N` ordinal disambiguation (see "Section addressing" below). Full-replace **preserves an existing valid frontmatter block** and section mode never touches one — see "Frontmatter is preserved unless the caller says otherwise" below.
- `move_note(from_path, to_path, rewrite_links=False, expected_hash=None)` — rename or relocate a note. Updates `notes_metadata.file_path` and `note_links.target_path` rows for the moved note. With `rewrite_links=True`, also rewrites `[[Old]]` / `[[Old|alias]]` / `[[Old#anchor]]` / `![[Old]]` / `[[folder/Old]]` **and markdown `[text](Old.md)`** forms (the markdown href is regenerated relative to the *linking* note's folder), in every backlink source **and in the moved note's own body** — `rewrite_sources` starts as `[from_rel]`. The rewrites run *after* the `renameat2` commits, so one that fails leaves a **partial success** naming the unrewritten sources (`_rewrite_failure_warning`); the move is not rolled back. The docstring must say so — "the link graph never disagrees with the vault bytes" is only true of the preflight refusal, not of the whole call. The rewrites are planned before anything changes and the plan is bounded twice: a rewrite that would push one source past the 10 MiB note limit refuses the whole move naming that source, and a plan whose originals plus rewrites across all backlink sources would exceed 256 MiB in memory refuses it naming the note count and the limit — both before any file is touched.
- `delete_note(path, permanent=False, expected_hash=None)` — soft-delete to `.trash/<YYYYMMDD-HHMMSS>-<basename>-<8 hex>` by default (the same non-replacing `renameat2` `delete_file` uses; the hex suffix is what makes two same-second deletes distinct); `permanent=True` unlinks through the parent descriptor. The indexer skips dot-dirs, so search/embedding cleanup happens on the next reindex pass.
- `set_frontmatter(path, updates, remove=[], expected_hash=None)` — structured YAML frontmatter mutation. Round-trips via `yaml.safe_dump(default_flow_style=False, sort_keys=False, allow_unicode=True)` (does not preserve YAML comments — any `# comment` is lost on the first call; the kwargs used to live in the tool description and moved here under #343). Leaves the body byte-identical. **Refuses a malformed block by name** rather than prepending a second one; only an effective mutation writes.

All write tools route through `src/services/vault.py::_atomic_write_at`, which stages the payload, `fsync`s it, publishes it **relative to the parent descriptor opened at validation**, and `fsync`s that directory afterwards — a crash mid-write cannot truncate the destination, and nothing that happens to the pathname meanwhile can redirect the write. The two publish shapes are not the same and the docstrings must not conflate them: an **overwrite** (`edit_note`, `set_frontmatter`, `write_file(overwrite=True)`) stages a named temp file in the destination's own directory and publishes it with a same-directory `os.replace`, while a **no-clobber** write (`create_note`, `write_file` by default) stages an unnamed `O_TMPFILE` inode and publishes it with `linkat`, refusing on a filesystem without `O_TMPFILE` unless `VAULT_ALLOW_NAMED_STAGING_FALLBACK` is set.

### Frontmatter is preserved unless the caller says otherwise

Issue #128. `read_note` strips the YAML block and full-replace wrote exactly
what it was given, so the natural agent read-modify-write — read a note, edit
the content portion, pass it back — **silently deleted the frontmatter**. In
the same family, `set_frontmatter` over a malformed block prepended a *second*
`---` block above the broken one and reported success, and `remove=` no-oped.
Destructive and silently-wrong writes, the class this product ranks highest.

- **`content` is the new body; a valid line-1 block is kept byte-identically
  ahead of it.** The separator is one `\n`, inserted **only** when the block
  slice does not end in a newline (a metadata-only note whose closing fence
  sits at EOF) and `content` is non-empty. The slice is the parser's own
  computed span — never `raw[:-len(body)]`, which is wrong for an empty body.
- **`content` is never classified, and that is the whole design.** Three audit
  rounds broke every attempt to infer intent from content shape: a line-1 `---`
  test breaks on bodies opening with a thematic break, a complete-valid-block
  test breaks on a stripped body that itself opens with a mapping-shaped fenced
  block — which is exactly what `read_note` returns for such a note. Intent is
  asked for instead: **`replace_frontmatter=True`** replaces the whole file
  (today's behaviour, now opt-in) and is the only way to drop or repair a
  block. It is in `edit_note`'s `_tracked` allow-list, because it is the
  difference an operator needs to see after a block goes missing. Combined with
  `append`/`find`/`section` it is the multi-mode error; with
  `operation="replace"` it is not, since both name full replacement.
- **A note with no valid block — absent *or* defective — is replaced wholesale
  by default.** There is nothing valid to preserve, and this keeps the repair
  path open without the flag.
- **Section mode resolves over the frontmatter-stripped body and reattaches the
  block**, restoring the read/write selector parity the spec already promised:
  a YAML `#` comment is never selectable and never counted by an ordinal, which
  it was on the write side. Over a **defective** block a section write is
  **refused by name** — resolving over raw bytes there lets a `#` line inside
  the broken block be selected and lets the replacement span swallow the
  closing fence. Reads are deliberately asymmetric: `read_note` still extracts
  from such a note, because a read destroys nothing.
- **`set_frontmatter` diagnoses before the empty-`updates`/`remove` no-op**, so
  a broken note is reported broken even for a call that would have changed
  nothing. Unclosed fence, YAML error and non-mapping (list, scalar, `null`,
  `~`, comment-only) each refuse naming the defect and the
  `edit_note(replace_frontmatter=True)` repair; `remove=` refuses identically.
- **Only an *effective* mutation reaches the serializer, compared
  type-sensitively.** Plain `==` conflates `True` with `1`, which would report
  a real type change as a no-op. The guard is also what stops a
  remove-of-nothing from dropping a valid **empty** block —
  `serialize_frontmatter({}, body)` emits no fences, so on a note whose body
  opens with a mapping-shaped fenced block that drop would promote the body
  prefix into active frontmatter. The guard compares the **final** mapping
  against an untouched deep copy, not the per-key bookkeeping: an update and a
  removal that cancel (`updates={"temp": 1}, remove=["temp"]`) record two steps
  and arrive back where they started, and the step-counting version waved that
  through into the serializer. Removing the last *actual* key does remove the
  block: no fences, no separator, exactly the prior body — and **if the body's
  own first lines are a mapping-shaped fenced block, that prefix becomes the
  note's active frontmatter.** Spec-mandated and caller-requested, unlike the
  accidental version above, but declared here because the outcome is the same
  shape.
- **Equality is type-sensitive, order-sensitive and signed-zero-sensitive.**
  `True == 1` and `-0.0 == 0.0` are both True in Python and both write
  different YAML, so either would report a real change as a no-op; floats go
  through `float.hex()`, which is exact for finite values and renders every NaN
  as `'nan'` (two NaNs are therefore the same value — YAML round-trips both to
  `.nan`). Mappings compare in order, because `safe_dump` runs with
  `sort_keys=False` and key order is part of the note's bytes. The walk
  memoizes visited `(id(a), id(b))` container pairs and treats a revisit as
  equal — a recursive YAML alias (`a: &A [*A]`) is valid input that
  `safe_load` returns as a self-referencing list, and without that even a
  remove-of-nothing raised `RecursionError`. Sound because `all()`
  short-circuits: an unequal pair propagates out before anything revisits it.
- **One partition, shared by read and write.** `parse_frontmatter` and
  `parse_frontmatter_diagnose` both call `_partition_frontmatter`, so a block
  `read_note` strips can never be diagnosed differently by a tool about to
  write. `parse_frontmatter` gained **exactly one** behaviour change:
  whitespace-only fenced YAML is a valid empty mapping for *every* consumer.
  That has to be shared — leaving the read side treating `---\n---\n` as
  absent while the write side preserved it makes the read-body round trip
  *duplicate* the block. The predicate is whitespace, tested **before** the
  YAML call: PyYAML refuses a bare tab, so asking it would make `---\n \n---\n`
  valid and `---\n\t\n---\n` a parse error.
- **A line ends at LF, CRLF or a lone CR, in the partition and in the heading
  scan alike.** `read_file` applies universal-newline translation, so a
  classic-Mac note reaches the read parser as LF and its block is recognized;
  the write paths read raw bytes. While either predicate knew only `\n`, the
  same file was stripped on read and diagnosed *absent* on write — full-replace
  deleted the block and `set_frontmatter` prepended a second one — and `.`
  matching `\r` made the whole file one line, so `## A\rold\r## B` scanned as a
  single heading running to EOF. `(?m)^…$` cannot express either rule in
  Python; both use explicit `(?:\A|(?<=\n)|(?<=\r))` / `(?=\r|\n|\Z)`
  boundaries, and CRLF is always matched before the bare CR alternative so a
  terminator is never split down the middle. **All three must move together** —
  the partition, the heading scan, and the fenced/inline code masker the scan
  runs on (`src/services/links.py`): fixing the partition alone turns section
  mode's safe "no ATX headings" refusal into a write against a bogus heading,
  and leaving the masker behind lets a heading inside a `~~~` block be selected
  on the write side while `read_note` hides it — the replacement then deleting
  the closing fence — while inline code, whose class ran across `\r`, joined
  two lines and masked a *real* heading. The masker is offset-stable by
  contract: every substitution is exactly as long as what it replaces — in
  **code points**, which is what every consumer stores and reports — because
  heading positions and `ExtractedLink.position` index the unmasked text.
  Since #150 the masker is a line scanner rather than a regex, and
  `clean_for_embedding` consumes it too: see "The fence grammar every consumer
  shares" below.
- **Widening the terminator rule must never narrow a `\s`.** The heading
  separator is `[^\S\r\n]+` — all whitespace except the three terminators —
  because `[ \t]+` drops a heading whose marker is followed by an NBSP, and a
  dropped heading shifts every later `#N` ordinal on an existing vault. The
  closing code fence still keeps the original `\s*`, line-crossing included.
  Only `$` is generalized, to "before any terminator, or end". A 45,630-input
  LF/CRLF differential over masking, parsing, outlines, links, extraction and
  replacement holds at **0 divergences**; that is the compatibility envelope,
  and it is what any future change to these patterns has to re-establish.
- **The heading's *trailing* run no longer keeps `\s*` — that constraint was
  deliberately lifted in #140 (2026-08), and this bullet is its history, not a
  live prohibition.** It used to read: the trailing run keeps the original
  `\s*`, line-crossing included, because `_section_body_span` compensates for
  it and narrowing it would change the bytes `edit_note(section=…)` writes on
  ordinary LF notes. That reasoning held the zero-divergence envelope above
  and was wrong about the compensation: the trailing run is what set
  `line_end`, so a heading followed by blank lines — or by a fenced block,
  which the masker turns into a run of *spaces* the run happily crossed —
  produced a `line_end` far past the heading line. The read
  (`extract_section`, from `line_start`) returned that region and the write
  (`replace_section`, from `body_start`) could not replace it, so a
  read-modify-write round trip duplicated it: a fence came back twice, blank
  lines grew +1, +2, +4 over three round trips. The run is now
  `[^\S\r\n]*`, and the load-bearing invariant is stated once: **a section's
  body begins at the first byte of the line immediately after the heading
  line.** See "Section addressing" below for the compat break that bought,
  and re-establish the differential envelope before touching these patterns
  again.
- **Declared staleness.** Notes already indexed under the old empty-block
  partition (the block surfacing as literal body text, and `note_links.position`
  measured against it) do not self-heal on an ordinary pass — change detection
  hashes the raw bytes before parsing, so unchanged bytes skip the reparse. The
  artifact is cosmetic and vanishingly rare; it heals on the note's next
  hash-changing edit or under the explicit per-index rebuilds
  (`make rebuild-tsvectors`, reset/re-embed). A parser-revision invalidation
  mechanism was judged not worth building **for that artifact**, and that
  judgement stands for it. #150 built one anyway, for a larger blast radius —
  a masker grammar change re-derives every note's links and tags — and it is
  the general mechanism now: `notes_metadata.extraction_version`, described in
  [indexing and embeddings](indexing-and-embeddings.md#re-deriving-after-a-grammar-change-150).
  A future parser revision should bump that marker rather than declare
  staleness again.
- **The round-trip guarantee is scoped, and both layers' docstrings say so:**
  it covers a complete, unwindowed whole-note read only (`section=None`,
  `offset=0`, and `truncated` false in the structured result). A truncated read
  must be paged to the end first. A `read_note(section=…)` response carries the
  matched heading line in its **`heading` field** and the body in **`content`**,
  and `edit_note(section=…)` takes exactly that `content` — the pre-#149 shape,
  where the response was one rendered string that *included* the heading line
  and the caller had to strip it, is gone; see "The read→write round trip is
  field-based" below for why no docstring may describe recovering the body from
  a rendered response.

### Mutations act on the path as named — never through a symlink

`validate_path` returns `(vault / rel).resolve()`, which **follows symlinks**. Every mutating tool used to act on that resolved path, so an in-vault alias `alias.md -> important.md` made `edit_note("alias.md", …)` rewrite `important.md` and report success for `alias.md` — a destructive write on a path nobody named (#54).

`open_mutable(rel, user_id)` in `src/services/vault.py` is the guard (`validate_mutable_path` is its single-shot form, kept for callers that only need the verdict), and it is what `write_file` / `write_bytes` validate with, so every mutation entry point is covered:

- the **parent** is resolved and must stay inside the vault. Symlinked *directories* inside the vault (shared attachment folders — a common Obsidian setup) therefore keep working; an ancestor pointing out of the vault is still the traversal error.
- the **final component is taken as named** and `os.lstat`-ed. A symlink — dangling included — is refused with an error naming the link's canonical vault-relative target ("`outside the vault`" when it escapes), so the agent can operate on the real note.
- it returns `resolved_parent / name` as `path` (and its vault-relative form as `rel`): the real directory entry the indexer sees. `move_note` takes `from_rel` / `to_rel` from the targets, so `notes_metadata.file_path`, `note_links` and backlink discovery agree with the filesystem for notes under a symlinked folder.

Applies to `create_note`, `edit_note` (all modes — `dry_run` refuses too, rather than diffing a note the caller did not name), `set_frontmatter`, `move_note` (source and destination), `delete_note` and `write_file`. `delete_file` already refused, via the anchored `vault_fs` walk.

**Reads are deliberately unchanged.** `read_note`/`read_file`/`list_*`/graph tools still follow links — an alias reading as its target is what a user expects from an alias, and a read cannot destroy anything.

### Resolve once, open the parent, then act on the descriptor (#59)

Resolving the parent at validation only helps if the rest of the tool never asks the kernel to walk that pathname again — and a `Path` *is* a pathname. `validate_mutable_path` returning one left a live race: a process that renamed the resolved parent directory and dropped a symlink at its name, or repointed the directory behind a symlinked vault root, **between two syscalls of a single write** sent the write to a directory nobody validated. `expected=` cannot catch it, because the decoy may hold byte-identical bytes.

So `open_mutable(rel, user_id)` is now the entry point for every mutation. It runs the same guard and additionally hands back a **`MutableTarget`**: the resolved `path`, the vault-relative `rel`, the final component `name`, and an **open parent directory descriptor**. Staging, the `expected=` read, publication, the permanent unlink and the `.trash` rename all run relative to that descriptor, so no pathname is resolved after validation. A directory descriptor keeps naming the same directory however its pathname is later renamed or relinked.

- **The root descriptor is opened first and never reopened by name.** Resolving the root to a pathname and only then opening that pathname left the whole guard resting on a name: the resolved root could be renamed away and a symlink left at its name in between, and the descriptor everything else anchors to would be a directory containment never saw. Pinning first inverts it — the root is an inode from the start — and `_require_same_directory` then checks that `vault.resolve()` still names that inode, because `rel` and the containment check are computed against the pathname and must describe the directory we pinned.
- The parent is opened from that already-open root fd by **one** kernel-enforced beneath-root lookup — `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)` in `vault_fs.open_dir_beneath` (#87). Resolution of the *pathname* happens first, so in-vault symlinked folders keep working; the lookup itself stays strict, so a component that *became* a link in the interval is refused rather than followed. Relaxing it to follow in-vault links was the other option and was rejected — it re-derives containment per component, which is the check-then-act this change removes, and it would weaken the primitive `/transfer/*` depends on. Two flags it deliberately does not carry: `RESOLVE_NO_XDEV`, which would refuse lookups *through* a mount point beneath the root and so break every read and write that works across a nested mount — a vault that spans mounts is fine for one tenant and stays fine — while fixing none of the three symlink races this section is about; and `RESOLVE_IN_ROOT`, which scopes `..` chroot-style rather than refusing it — `_split` stays in front and refuses `..`, absolute paths and NUL bytes lexically, because `RESOLVE_BENEATH` *scopes* `..` too (`A/../A` succeeds at the kernel) and nothing here is normalised on the caller's behalf.
- **The `RESOLVE_NO_XDEV` omission is a containment non-issue for *one* tenant, and it is exactly what makes a nested *second* tenant reachable (#199).** The paragraph above used to stop at "a vault that spans mounts is fine", which is true and was read as the whole story. It is not: when two active users' `vault_path` values name overlapping directories — an ancestor/descendant pair, or a bind mount or symlink aliasing one root as two — the inner tenant's files genuinely are beneath the outer tenant's root, `RESOLVE_BENEATH` agrees they are contained, and `read_note`, `edit_note`, `write_file` and `delete_note` reach across the boundary while the containment check says everything is in order. **The fix is not this flag.** Turning `RESOLVE_NO_XDEV` on would convert a two-tenant misconfiguration into a one-tenant outage and still miss the same-filesystem cases; the roots are compared instead, by inode identity and canonical containment, at assignment time and at every pass entry point, and an affected pair is refused before any tool body runs. See "The vault-root overlap guard" in [vault-roots-and-tenancy.md](vault-roots-and-tenancy.md).
- **A *grafted* second tenant is still reachable, and that is a declared residual.** `mount --bind /vaults/b /vaults/a/inner` leaves both root inodes distinct and both canonical real paths outside each other, so neither of those two checks sees it — and `RESOLVE_BENEATH` will happily walk into the graft. User A can then read, overwrite and delete every note in B's vault through the ordinary write tools, and A's index pass files B's notes under A's `user_id`. That is accepted limitation **L1** of the overlap guard (with **L2**, an accessible alias of a root that could not be examined, as the same class); the owner accepted both permanently on 2026-09-21 (#262, detection not funded — see "Accepted limitations" in [vault-roots-and-tenancy.md](vault-roots-and-tenancy.md) for the operator rule that replaces it). Treat `/vaults/` and the compose file's mounts as an admin-trust boundary.
- `MutableTarget.dir_fd` creates a missing parent on first use; `parent_fd` never does. Deferring creation out of validation keeps a refused write (an over-cap body) from littering the vault with empty folders, and stops a read helper from `mkdir`ing.
- `write_file_at` / `write_bytes_at` / `read_bytes_at` take the target, not a `Path`. The string-taking `read_bytes` / `write_file` / `write_bytes` are single-shot conveniences that open and close their own target; if you find yourself calling one *after* `open_mutable`, you have reintroduced the bug.
- `_atomic_write_at` stages with `O_CREAT|O_EXCL|O_NOFOLLOW` (a planted symlink on the temp name is an `EEXIST` we step around, never a decoy we truncate) and **`fsync`s the payload before publication** — without that, a crash just after the rename can publish a note whose data blocks never landed.
- **The destination directory is `fsync`ed *after* publication too, and so is the parent of every directory the call created** (#97). The payload flush makes the contents durable and says nothing about the entry that names them, so without this half a crash loses the write entirely; and flushing the note's own parent while the entry naming *that* parent is still only in the page cache loses the whole new folder, so `create_note("New/Folder/x.md")` flushes `New/Folder`, `New` and the root — outward to the first directory that already existed. `ensure_parent` records what it created (a component another writer won the race to is not ours to flush). **A failure of any of those flushes is logged and the write reported as the success it is** — see the asymmetry below; do not "fix" it into an error.
- **The no-clobber publish never exposes a staging name at all — on either write path** (#59 for notes, #92 item 1 for transfers). It stages into an `O_TMPFILE` inode — no directory entry, nothing to observe, replace or race — and publishes it with `linkat` through `/proc/self/fd/<fd>`. That also means there is nothing to clean up: a *named* staging file has to be unlinked, and an unlink is by name, so it can only be guarded by an identity check followed by the removal, which is check-then-act and could delete a substitute planted in between. `O_TMPFILE` removes the step rather than guarding it. **Do not add `O_EXCL`**: with `O_TMPFILE` it means "this file may never be linked into the filesystem", which makes the publish `ENOENT` — the opposite of its usual meaning. Two kernel details that look like blockers and are not: `linkat`'s `AT_EMPTY_PATH` form needs `CAP_DAC_READ_SEARCH` (an ordinary container has none) while the `/proc` magic link does not, and the "cannot link a zero-link inode" rule applies to an inode whose names were *removed*, not to one created `O_TMPFILE`. Verified on the deployment kernel at `CapEff=0`. `vault_fs.create_nameless_temp` / `vault_fs.link_staged_inode` are the one implementation of both halves — `vault.py` holds `_link_staged_inode` / `_proc_fd_available` as aliases, because a second copy is how the two paths drifted apart before. **This describes the mode the probe selects where `O_TMPFILE` works**; where it does not, `UnsupportedFilesystem` names `VAULT_ALLOW_NAMED_STAGING_FALLBACK` and only that flag buys the by-name form back (below).
- The **overwrite** publish is `renameat`, which is inherently by name, so its staged inode must acquire one. The two paths differ in *when*. A note write stages under a name for the whole call (`_create_temp_exclusively`, beside the destination), which is right for a write that completes in one call. A transfer stages unnamed and materialises a transient name **inside the publish gate**, immediately before the fingerprint check and the rename, in `.transfer-tmp` and never in the destination directory — the name then exists for two syscalls in a `0700` directory owned by this process, instead of for a multi-minute body plus an unbounded wait on the gate's row locks (D20). Both then run the same guards: an identity check immediately before the rename that the name still refers to the inode we wrote (`vault._require_staged_name`, `vault_fs.require_staged_name`), narrowing the substitution window to that one syscall; and a discard that unlinks **only** while the name still refers to our inode, otherwise leaving it in place and logging (`vault._discard_temp`, `vault_fs.discard_staged_name`). The failure direction is to leave litter, never to remove something we cannot prove is ours — answering a substitution by deleting the substitute is the same destructive-write class, just aimed elsewhere. The check narrows the window; it does not close it, and a substitution landing between the check and the rename is still published — declared, not a gap.
- **`VAULT_ALLOW_NAMED_STAGING_FALLBACK` is one flag for both write paths, default off** (#103, D27), **and both paths honour it.** Some servers refuse `O_TMPFILE` outright: TrueNAS SCALE's NFS export answers `EOPNOTSUPP` as root, on a second export, under NFSv4.1 and NFSv4.2, and still after a NAS upgrade, while named staging with a `link()` publish works on the same mount. It is deliberately one knob rather than two, because two would permit a deployment with a working `create_note` and a refusing upload — a state nobody chose and nobody can diagnose from either symptom alone. There is no `TRANSFER_*` variant and no per-path override.
  - **Both halves have landed** (the transfer path with the original change; the note path with #103's contributor PR, gate-hardened in #114 and archived in #116). Unset, both paths refuse on such a mount with a message naming the flag; set, the transfer path stages under a name in `.transfer-tmp` and the note path's no-clobber writes (`create_note`, `write_file(overwrite=False)`) stage under a name beside the destination. Note overwrites always staged under a name — a replacing rename has no by-descriptor form — so the flag never governed them. The archived `vault-write` spec states the fallback clauses; the interim wording that only the transfer path honoured the flag is gone with it.
  - **The probe selects the mode, once per root, and it never flips.** `probe_publication` exercises unnamed staging and by-descriptor publication alongside the hard link and the two flushes, and its cached per-root result *records the staging mode*; every publication on that root reads it back. A root that staged one upload without a name and the next one under a name would make the window each upload ran in unknowable after the fact. Flag off and unnamed staging unavailable → the probe raises, so **no token is minted and no body is streamed**. Flag on → the named mode is selected, but only after the primitives *it* needs have been established too; the flag buys back named staging and nothing else, so a root that cannot flush a directory is still refused.
  - **The fallback carries two guards the pre-change transfer path did not have.** Today's publish ran no staged-name identity check and unlinked the staging name unconditionally. The fallback inherits the transient name's guards rather than reverting past them — a name that lives for the whole streaming window needs them more, not less.
  - **The window it reopens is declared, and the two fallbacks are not equal.** A named staging file carries a directory entry for the whole streaming window, so the substitution the unnamed mode closes structurally is open again for that window, narrowed by the identity check. The transfer path stages in `.transfer-tmp` — `0700`, owner-checked, dot-prefixed, skipped by the indexer and refused by every tool's hidden-path guard — so no agent, no capability and no vault tool can reach a staged name and the residual adversary is a process running as this uid, which can rewrite the destination directly and needs no race. The note path stages beside the destination, in a directory the vault's own tools can write to. The transfer fallback's window is the **narrower** of the two; do not document them as equivalent.
  - **It announces itself once, on first exercise.** One `WARNING` per process the first time a call actually stages under a name — not when the flag is set, not when the probe selects the mode — plus `vault_named_staging_fallback_active` on `/health`, one field for both paths. That distinction is the whole value of the signal: it separates an operator who enabled the flag defensively from a mount that is taking the fallback. `/health` reads process state and **never re-probes**; a probe writes.
  - One consequence for the sweep: `.transfer-tmp/.tmp-*` older than 24 hours has nothing *new* to collect in the unnamed mode (the kernel frees an unnamed inode when the last descriptor closes), but an abandoned or killed upload in fallback mode leaves a staged file exactly as the pre-change path did. The sweep stays for both that and pre-change litter.
- No-clobber never degrades to a replacing rename: `EPERM`/`EOPNOTSUPP`/`EXDEV` raise `UnsupportedFilesystem`.
- **Moves that rewrite links are serialised process-wide** (`_MOVE_REWRITE_LOCK`, held across preflight *and* rewrites — exactly the span descriptors are pinned for). Two moves each inside their own budget can still exhaust the table between them, so the bound has to hold for the process, not per call. Plain moves pin two descriptors and are not serialised.
- **Anchoring costs descriptors, and `move_note(rewrite_links=True)` is the one place that matters.** Each *planned* rewrite pins one open parent fd from its preflight read until its post-move write — that single descriptor is what makes the two provably the same directory — and the preflight must finish before the move commits so an over-cap rewrite can still abort it. Sources that turn out to need no rewrite are released at once, and each planned one is released as soon as its write lands, so the peak tracks planned rewrites rather than backlink count. Beyond that the plan is bounded by `config.max_move_rewrite_sources()`, derived from `RLIMIT_NOFILE` (soft limit minus `MOVE_REWRITE_FD_RESERVE`) — **with no floor**, because a floor guarantees the exhaustion the cap exists to prevent on exactly the processes that cannot afford it. Exceeding the budget aborts the move *before any mutation*, and so does an actual `EMFILE`/`ENFILE` during the preflight: running out of descriptors says the plan is too big for this process, not that one source failed, and treating it as a per-source failure moved the note while silently dropping the rest of the rewrites. Same shape as `MAX_MOVE_REWRITE_BYTES`, same reason.
- `move_note` publishes with one `renameat2(RENAME_NOREPLACE)`, not `link` + `unlink`. The old shape could unlink a *different* inode than the one it linked, destroying a file that replaced the source in between. `delete_note` soft-deletes through `vault_fs.soft_delete_at`, sharing that primitive with `delete_file`. **Both parent directories are `fsync`ed after either rename lands** (#97) — the trash directory counts as one of them — as is the parent of a permanent unlink; every one of those flushes is logged and swallowed, never reported.
- **`move_note` identifies what it moved, before it moves it.** `renameat2` relocates whichever inode is at the source when it runs — the property that keeps a replacement from being destroyed — so the regular-file check that ran before the preflight does not bind the commit. `_pin_source_inode` takes an `O_PATH|O_NOFOLLOW` fd of the source first (it works for a link or a directory too, and has no side effects), and **retains that descriptor through the forward rename, verification and any rollback**. `_verify_the_moved_inode` compares its identity with an `lstat` of the destination through its parent fd. Closing the witness after sampling `(dev, ino)` allowed an unlinked source's number to be reused, falsely identifying its replacement as the witnessed inode (#219). The context manager now closes on every exit; an unavailable identity keeps the existing unverifiable outcome. Three outcomes, and the last distinction is the point: our inode and a regular file → the move stands; **our** inode but a directory or a symlink → roll back with a second `RENAME_NOREPLACE` (as `soft_delete_at` does) and refuse; **not** our inode, or unidentifiable → report where things are and roll back *nothing*, because moving it away would relocate a third party's file on the strength of a name. The database is never updated on any refusal, and every post-rename failure becomes an explicit result — by then the file has been published somewhere and a traceback would leave the caller with no idea where. Unlike the soft delete, a **symlink** is refused too: a link is inert in `.trash` but not at a move destination.
- The leaf is re-`lstat`ed through the parent fd, and a leaf that became a symlink between validation and the act is **named as one** by every mutating tool. The read-modify-write tools (`edit_note`, `set_frontmatter`, `delete_note`, `move_note`'s source) and `write_file` check before acting, via `_leaf_state_error`; the creating tools (`create_note`, `write_file`, `move_note`'s destination) check on the no-clobber refusal, because `link`/`renameat2` reject a plain file, a directory and a symlink with the same `EEXIST`. Neither "not found" (which invites the agent to create it, over the link) nor a bare "already exists" nor a silent success is acceptable: `write_file(overwrite=True)` would otherwise replace the link and report "Wrote N bytes" for an alias the caller still believes in.

**The accepted residual, precisely.** The claim this is entitled to, in the words every artifact of #87 uses: **every below-root directory descriptor a call uses as a pathname anchor comes from a lookup the kernel proved beneath the vault root at the moment it resolved, and no directory descriptor retained from a creation descent is ever returned to a caller or used as a pathname anchor — so no operation is ever redirected into a directory that was never beneath the root.** Scope that exactly: it is about **directory** descriptors used as pathname anchors. A call's own staged payload descriptor is created by that call and published through by descriptor, and never anchors a pathname, so the broader "no descriptor whose containment the kernel did not check is ever acted through" is false and must not be written anywhere. Nor is "nothing outside the root is ever written" — that was the claim review rejected, and the two bullets below say why. What remains is substitution at the leaf, plus what a lookup structurally cannot promise:

- the leaf can be swapped for a symlink between the guard's `lstat` and the read or write. `O_NOFOLLOW` turns that into `ELOOP`, which the tools report; the link is never followed and nothing outside the named directory is touched.
- **an adversary who can write to the destination directory itself** can still win the `renameat` race on an overwrite publish. Say it plainly: that adversary can also just edit the note directly, so it is outside the threat #59 addresses — redirection through an *ancestor* or the *root*, where the attacker never had access to the destination at all. The no-clobber publish has no such window (nothing it stages is ever named), unless `VAULT_ALLOW_NAMED_STAGING_FALLBACK` is set, which is the operator's declared decision to take it back.
- **creating a missing directory has no beneath-root form** (#87, D22). The *lookup* window is gone: `vault_fs.open_dir_beneath` is one `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)`, so there is no interval between components for an ancestor rename to exploit. But `mkdirat` has no such form, and no syscall creates a directory *and* proves the path it created it under stayed beneath a root. So creation is still one component at a time — carrying **no** descriptor across a creation: each `mkdirat` goes through a fresh beneath-root lookup of the prefix that already exists, dropped at once, and the descriptor the caller finally gets comes from a fresh lookup of the whole path performed *after* the creation. What a race can still cost is at most one **empty** directory per component, **per creation descent**, in a place the winner already controls — never a file, never file content, never something a tool reports success about. The bound is per descent and one call can have more than one: an upload walks its destination twice with creation enabled (a cheap up-front walk so a bad path costs one syscall rather than a whole body, and the authoritative walk inside the publish gate), a note write once. **Do not try to clean it up** — an `rmdir` by a name the caller chose is the same delete-the-substitute hazard `_discard_temp` and `soft_delete` refuse.
- **a lookup proves containment when it resolves, not afterwards** (#87, D26). `RESOLVE_BENEATH` proves the path stayed beneath the root *during that resolution* and says nothing about the future — it cannot: the descriptor it returns keeps naming the same directory however that directory's pathname is later renamed, which is the entire reason #59 anchors to a descriptor rather than a name. So between the final lookup and the publish — the transfer gate's destination walk to its `linkat`/`renameat`, a note tool's `open_mutable` to its publish — a process that can rename a vault ancestor can move the resolved directory out of the vault, and the call publishes into it, wherever it now is, and reports success. Nothing was *redirected*: the bytes went to the directory the caller named, which somebody else moved. Excluding it would need an operation the kernel does not offer, and re-verifying by walking `..` upward from the descriptor is check-then-act one level up — the class of bug #59 exists to remove. **Retained, not introduced**: the per-component walk had this interval too, underneath the larger window it did not close.
- a **read-modify-write overwrite** (`edit_note`, `set_frontmatter`, `move_note`'s link rewrites, and since #428 `complete_task`, `update_task` and `add_task`, which publish through the same `write_file_at(expected=…)`) is optimistic, not linearizable: `expected=` compares the current bytes immediately before the rename and a writer landing inside that window is still overwritten — the same guarantee level as the transfer fingerprint check, declared rather than implied. **`expected=` is server-internal and its window is the tool's own read→rename interval, not the caller's.** The bytes it compares are the ones this call read, so it structurally cannot see a change that landed between the *caller's* `read_note` and its write. That second window is what the caller-visible **`expected_hash` precondition** closes (#205) — see "Write preconditions" below. The two are a **pair**: neither subsumes the other, neither is removed, and a matching `expected_hash` does **not** exempt a call from the `expected=` compare. Any wording that lets an agent read `File changed while editing` as covering its own read→edit round trip is still a bug in the docstring; so is any wording that lets it read `expected_hash` as covering the publish.
- **An unguarded `write_file(overwrite=True)` remains an unconditional replace** when required mode is off. Supplying `expected_hash` adds the caller-to-call check and passes the observed bytes to the same final comparison the note tools use. `request_upload(overwrite=True)` separately binds the incumbent's fingerprint at mint time. Since #447 it does refuse `concurrent_write` when the target's identity, group, mode bits or ACL change during the call (see "Published file permissions" below); a content-only change is still overwritten.
- The **no-clobber** publish (`create_note`, `write_file` by default) has no window at all (`link()` is kernel-atomic), and neither does the soft delete or `move_note`'s own publication (one `renameat2(RENAME_NOREPLACE)`).

All of these are properties of concurrent editing, of an attacker who already holds the destination directory, or of what the kernel offers — not of path resolution: the write always lands on the path the caller named, in the directory that was validated.

An in-vault `..` (`Folder/../note.md`) is also refused by `validate_mutable_path` — a mutating tool never resolves a component away — but with a message naming the normalised path rather than "Path traversal denied", which would be a lie the caller cannot act on. Reads still resolve `..`.

## Published file permissions (#447)

Every publication puts a **new inode** at the name: an overwrite renames a staged file over the old one, a no-clobber write links an `O_TMPFILE` inode in. Staged inodes are created 0600 so nobody else can read the bytes while they are written, and the staged inode *is* the published one, so whatever permissions the file should have must be written onto it before it is published. #95 did that with one `fchmod(fd, vault_fs.default_file_mode())` — `0o666 & ~umask` — on every write. That assumed the umask alone decides a new file's mode, and it is wrong twice. Under a directory **default ACL** the kernel ignores the umask, and a `chmod` on an inode carrying an ACL rewrites the ACL mask from the group bits: a group granted `rwx` by the folder got `mask::r--`, so every file the server created or edited was read-only to that group. And because each edit is a new inode, a 0600 note came back 0644 after any edit. #447 replaces the fixed mode with two rules, in `vault_fs` (`edit_plan`, `create_plan`, `translate`, `apply_plan`), shared by this path and the transfer path ([file transfer](file-transfer.md#publication-permissions-447)).

**The two rules.** The owner's decision, in his words: "keep a note's existing permissions on edit". Everything else in this section is the change's design.

- **Edit** — the publication replaces an existing regular file: the published file gets that file's permission bits (`st_mode & 0o777`; setuid, setgid and sticky are never carried), its POSIX access ACL (`system.posix_acl_access`, or none if it had none — an ACL the staged inode inherited from the folder is *removed*) and its gid. All three are read from the replaced file through a descriptor. This covers `edit_note`, `set_frontmatter`, the three task write tools, both publications of `move_task` (#430: the destination insert and the source removal each keep their own note's bits, ACL and group; `to_path` must exist, so neither is ever a create), `move_note`'s link rewrites in other notes and `write_file(overwrite=True)` over an existing file.
- **Create** — the name did not exist (or held something other than a regular file): exactly what `open(O_CREAT, 0o666)` gets in the destination directory. Where the directory has a default ACL, its `USER_OBJ`, `MASK` (or `GROUP_OBJ` without one) and `OTHER` are ANDed with `rw-`, named entries are copied, and the umask is not applied — the kernel's own create rule. Without one, `0o666 & ~umask` (`default_file_mode()`, whose only caller this now is). The gid is the directory's when it is setgid, otherwise the gid observed on the staged inode this call just created — never `os.getegid()`, which is not what an ordinary create gets. This covers `create_note`, `write_file` by default and `write_file(overwrite=True)` at an absent name. Because the rule follows the folder exactly, a folder whose default ACL grants write to "other" gives a world-writable note, as it does any other program's file.

Every publication computes one plan, `(wanted_gid, mode, acl | None)`, and **no plan falls back to the other**. `apply_plan` writes it onto the staged inode in a fixed order: the gid (`fchown(fd, -1, gid)`, only when it differs), then the ACL (written explicitly, or removed — never left to inheritance), then the mode (`fchmod`, consistent with the ACL). The ACL is encoded and decoded in-process (`parse_acl`, `pack_acl`: little-endian version 2, then `<HHI` entries) and written with `os.setxattr`, so there is no `setfacl` or ACL library dependency. `parse_acl` refuses a wrong version, a bad length, an unknown tag, permission bits outside `rwx`, a missing base entry, named entries without a mask, and out-of-order or repeated entries; the kernel never returns those, and one that arrives anyway is not something to guess about.

**Group translation, when the wanted gid cannot be set.** The server can give the new inode a group only if it is a member of it (or holds `CAP_CHOWN`, which no documented deployment has). When `fchown` fails with `EPERM` or `EINVAL` (unmapped in a user namespace), the publication proceeds under `translate`, never refuses and never switches rules. With POSIX ACLs: the rule's ACL — or the minimal ACL of its mode — with `GROUP_OBJ` set to `---` and a named `GROUP` entry for the wanted gid carrying what `GROUP_OBJ` had; the rule's mask, or the OR of the group-class entries when it had none; kernel sort order. When the rule already names the wanted gid, that entry is left **exactly** as it is: the kernel grants a request only when one matching group entry holds all of it, so a union could grant what neither entry did. Without ACLs (**mode-only**), the group bits are cleared and the other bits ANDed with them — permitted only when the rule has no ACL, because a mode cannot express a denying named entry (`g:<g2>:---` with `o::rw-` would hand `<g2>` write through "other"). When the rule has an ACL and writing the translated one fails for any reason, the write is refused. The design proves the property this buys (design D3, walking `acl(5)`'s evaluation order): **for every unprivileged principal other than the server and the replaced file's previous owner, the published file grants a subset of what the rule grants**. On an edit the named entry is the visible trace: a note whose group the server is not in comes back with `group::---` and `group:<g>:…`.

**Where the steps sit in `_atomic_write_at`, and why there.**

1. stage at 0600, write the payload;
2. **P1** — capture the leaf (overwrite branch only) and the directory through `target.dir_fd`, plan, `apply_plan`;
3. the existing single `fsync` of the staged file;
4. **P2**, overwrite branch only — capture the leaf again, through the descriptor the `expected=` comparison is about to read from, **before** it reads and compares the bytes; with no `expected=`, through a fresh `O_PATH | O_NOFOLLOW` descriptor at the place the comparison would be, immediately before `_require_staged_name`;
5. compare, rename, flush the directory, as before.

A capture is `fstat`, the ACL read, `fstat` again. The read uses the comparison's descriptor when there is one, otherwise `/proc/self/fd/<n>` of an `O_PATH` descriptor (an `O_PATH` descriptor cannot be read directly); on a host without `/proc` it opens the name `O_RDONLY | O_NONBLOCK` and requires the same inode, so only a file the server cannot read is refused there. A changed `(st_dev, st_ino, st_ctime_ns)` between the two `fstat`s means the read may belong to neither state, and is the in-call conflict. Any P1/P2 difference — identity, gid, mode bits, ACL bytes, a regular file appearing or vanishing — publishes nothing and raises `File changed while editing: <name>`, which the tools answer `concurrent_write` with their existing retries, with or without `expected=`. The reasons for this shape, which are the ones a later change is likely to re-litigate:

- **Apply before the flush, so the one `fsync` covers it.** `fsync` flushes the inode's metadata and xattrs with its data, so a crash shows the old file or the new file with its final permissions, and no write pays a second flush.
- **A P2 difference is a conflict, not a re-apply.** Re-applying would need a second `fsync` inside the compare-to-rename window, lengthening the very window `expected=` exists to keep short. A refusal costs one retry and publishes nothing.
- **P2 precedes the byte comparison.** Nothing is added between the comparison and the rename: **the compare-to-rename window is exactly what it was before #447**. Do not move the capture after the comparison "so it is fresher".

**The named staged copy is verified before P2.** A note or raw-file overwrite (and the named no-clobber fallback) stages under a `.tmp-*` name beside the note, and from `apply_plan` on that file carries the note's own permissions — so whoever may write the note may write the staged copy, and `_require_staged_name` proves only that the name is still our inode, not that its bytes are ours. `_require_staged_bytes` therefore checks, after the single `fsync`, that the name is our regular inode of the payload's size and holds exactly the payload (bounded chunks against a `memoryview`, read back through the staging descriptor, which is opened read-write, so on a local filesystem a kept mode without owner read does not fail it; on a network filesystem whose server re-checks every read without an owner override it can, and there the comparison is skipped and the write proceeds, identity and size still checked, but only when the applied permissions give the owner no read; otherwise the refused read refuses the write (L15)); any difference is `File changed while editing`. It runs **before** P2 and the comparison so nothing is added between the comparison and the rename. The interval after it is accepted limitation L14: the principal who could alter the copy there could write the note itself at any moment, and closing it needs nameless or private-directory staging for overwrites (#451). Uploads are not affected: their named staging lives in `.transfer-tmp` (0700) and their unnamed staging has no name.

**Refusal, never a silent fallback.** `ENODATA` from an ACL read means "no ACL on this inode"; `EOPNOTSUPP`/`ENOTSUP` from a read or a removal means "no ACLs on this filesystem", and such a filesystem keeps the mode-only behaviour: an edit keeps the bits, a create gets `0o666 & ~umask`. Any other failure to capture or apply the rule — an ACL read or write, `fchown` with anything but `EPERM`/`EINVAL`, `fchmod`, an unparsable ACL, a required ACL write refused as unsupported — raises `vault_fs.PermissionsNotApplied` before anything is published. It is an `OSError` and deliberately **not** a `VaultFSError`, which the tools map to `validation_failed` (telling an agent its arguments were wrong); through their `except OSError` it is an `io_failure` whose text names the step and errno and says nothing was written, and one ERROR line, `file permissions not applied; nothing was written: step=… errno=… path=…`, gives an operator the rest. No fallback is provably never broader: the staging 0600 strips a group's access silently, which is the bug, and `0o000` locks the server out of its own note. What remains to fail on an inode the server owns is `EIO`, `ENOSPC`/`EDQUOT`, `EROFS` or an LSM denial, under which the write is in doubt anyway, and a refusal with nothing published is harmless to retry.

**Directories.** `_create_descent` reads the parent's default ACL before each `mkdirat`. Where there is one, the mode argument is 0o777, so the kernel applies the default ACL exactly as `mkdir(1)` does; 0o755 had given a group-`rwx` folder `mask::r-x`, so the group could not create files in a folder the server made. Where there is none, or the read fails for any reason, it stays 0o755, byte for byte what it was, and the directory path never refuses. (0o755 versus `mkdir(1)`'s `0o777 & ~umask` outside a default ACL is deliberately left alone here.) `.transfer-tmp` is the exception: `open_staging_dir` passes `follow_default_acl=False`, so it is made 0o755 under any ACL and tightened to 0700 straight after, never briefly group-writable.

**Do not undo these:**

- **Do not reintroduce a fixed mode for edits, or `fchmod` to the umask default.** Under a default ACL it is #447's narrowing, and on an edit it replaces whatever mode the file had.
- **Do not fall back to the create rule when an edit's group cannot be kept.** That was the first design, and Codex's spec review showed it publishes a private note with its folder's grants (the server's own 0600 note in a folder whose default ACL grants other `rw-`). Translation gives that note `group::---`, `group:<g>:---`, `mask::---`, `other::---`: nothing to anyone but the owner.
- **Do not add a uid `fchown`, a named entry for the previous owner, or a refusal when the owner differs.** The new inode is the server's. Bits do not bound an inode's owner (the owner can always `chmod`), the bytes are new, a uid `fchown` needs `CAP_CHOWN`, which no documented deployment has, and refusing would break edits that work today on notes created on disk by another account.
- **Do not take the P2 capture after the byte comparison**, or re-apply on a difference (above).

**Accepted limitations.**

- **L1.** Files earlier releases narrowed or widened are not repaired; the README's upgrade note says how an operator can.
- **L2.** The owner uid is not kept: the previous owner becomes an ordinary principal and can lose owner-class access, or gain where its owner class was lower than its group or other class.
- **L3.** Under group translation, members of the server's group who match no other entry lose access they had through "other"; where the rule already named the wanted group, its members lose what only the owning-group entry granted. Both narrower.
- **L4.** NFSv4 and richacl ACLs are not preserved; only `system.posix_acl_access` is.
- **L5.** Other xattrs (`user.*`, `security.*`, `trusted.*`) are lost on edit, as before.
- **L6.** Hard links are broken by the rename, as before.
- **L7.** A permission change after the P2 capture and before the rename is lost with the replaced inode.
- **L8.** `move_note` keeps a moved file's mode and ACL across folders with different default ACLs, as `mv` does (a rename keeps the inode).
- **L9.** In a user-namespaced container, ACL entries naming ids outside the map read back as the overflow id and are written back as it, or refused `EINVAL` (`io_failure`). No documented deployment uses one.
- **L10.** A directory's default ACL changed during a call is not seen by that call's create plan.
- **L11.** A default ACL removed between the directory read and the `mkdirat` gives a folder of `0o777 & ~umask`.
- **L12.** An upload's refusal for a permission failure is a generic HTTP 500 with the claim released.

L13, which concerns uploads only, is in [file transfer](file-transfer.md#publication-permissions-447).

## Write preconditions: `expected_hash` and `content_hash` (#205)

The failure this closes is **lost update from stale client state**: an agent reads a note, spends a turn deciding, and writes back a result computed from bytes that are no longer on disk. `expected=` cannot see it — it compares the bytes *this call* read. So the caller gets a token for the bytes *it* read.

**The digest, defined once.** `content_hash` is `"sha256:"` + the **lowercase** hex SHA-256 of the **complete raw bytes of the file as stored on disk** — every byte, in file order, no universal-newline translation, no frontmatter stripping, no windowing, no re-encoding. 71 characters. `vault.content_hash_for_bytes` is the only producer; the formal requirement lives in `openspec/specs/vault-write/`. Three things it is not, and every docstring that mentions it says so:

- **not a hash of any body or response field.** A note with frontmatter, or with CRLF terminators, has a `content_hash` that a hash of `read_note`'s `content` cannot reproduce. It is a token to hand back, never something a caller computes.
- **not `notes_metadata.content_hash`.** Same algorithm, different input — that column hashes the *translated text*, deliberately, so a CRLF note's hash does not churn. Do not redefine it; doing so would mark every CRLF note changed and re-embed the vault.
- **not section-scoped.** `#N` ordinals are positional, so a body-only digest could certify an unchanged body while an insertion above it changed which section the selector names. Whole-file only, in every read mode and every write mode — which makes the narrowest write mode the most conflict-prone, and is why the argument is optional.

**Only the canonical form is accepted on input.** `sha256:<64 lowercase hex>` and nothing else. Bare hex, uppercase hex, surrounding whitespace, another algorithm prefix, a wrong length — each is `malformed_precondition`, never a mismatch. That is what turns "you handed me the index column's value" into a message the caller can act on rather than a conflict it cannot diagnose.

### Two windows, and they are a pair

| window | closed by | refusal |
| --- | --- | --- |
| the caller's read → **this call's read** | `expected_hash` (caller-supplied, optional) | `stale_precondition`, naming the file's current hash |
| this call's read → **this call's rename** | `expected=` (server-internal, always on where it applies) | `concurrent_write`, prose unchanged |

Neither subsumes the other and neither was removed. A matching `expected_hash` does **not** disable the `expected=` compare; a test asserts an agent can tell the two apart **by code** rather than by prose shape. What remains after both is the rename syscall itself, against an adversary who can already write the destination directory — the residual declared since #59.

### The precedence ladder, and why the order is the design

1. **syntax** — a non-canonical hash is `malformed_precondition` (for a *read-only* caller of a write tool the body-boundary permission gate answers first, #358 L5), decided **at the tool's entry: before path resolution, before `_leaf_state_error`, before any read**, in every tool and every mode. `_precondition_syntax_error` is therefore a *separate* helper from the comparison, and a pure function of the argument. It wins over not-found, over a symlinked leaf and over the size cap — a caller told "not found" for a call whose argument was never valid fixes the wrong thing.
2. **no incumbent** — a tool or mode that can never bind incumbent bytes (`create_note`, `write_file(overwrite=False)`, an overwrite of a path with no file at it) is `no_incumbent`.
3. **unavailable** — an incumbent larger than the cap this tool may read is `precondition_unavailable`, naming the cap. "I could not check" and "I checked and it differs" are different facts; answering the first with the second sends the caller after a hash it can never obtain.
4. **required** — an enforceable call supplying no hash while `WRITE_PRECONDITION_REQUIRED` is on is `precondition_required`. Over-cap **outranks** it, for the same reason.
5. **comparison** — a digest that differs is `stale_precondition`.
6. **publication** — the existing in-call compare, reported as `concurrent_write`.

**The comparison runs immediately after the in-call read and before mode dispatch, the result size cap, the `dry_run` diff and every no-op or defect determination.** Ordering here is observable and therefore normative: a unified diff, a "no changes" answer, or a frontmatter-defect report computed against a base the caller does not hold is a *wrong answer*, not a cheap one. Do not "optimise" the check later in the function.

**Bounded incumbent reads.** Every read this capability adds is bounded by the cap that already governs that tool's content — `MAX_NOTE_BYTES` for a note tool, `MAX_FILE_READ_BYTES` for a raw-file tool — with the size taken from an `fstat` on the descriptor the tool **already holds** and the read performed through that same descriptor (`_read_incumbent`), so the bytes measured are the bytes hashed and no second pathname is resolved. A tool that reads nothing today when unguarded (`move_note`, `delete_note`, `write_file`, `delete_file`) performs the read **only** when a hash is supplied or required mode demands one. `edit_note` and `set_frontmatter` already read the incumbent, so they feed their existing bounded read into the ladder rather than performing a second one; an over-cap file there is `precondition_unavailable` when guarded and today's `Failed to read` when not.

Guarded move/delete incumbent-read failures return an in-band read error
before any rename, trash entry or unlink. An unreadable leaf or a leaf
replaced with a symlink must not escape as an SDK exception. Moves pin the
source inode; deletes act through the pinned parent directory. Neither does
a second byte comparison after the preflight check, so an in-place edit in
that interval remains an accepted race.

**The final byte comparison is bounded too.** `_atomic_write_at` reads at
most `len(expected) + 1` bytes through the pinned parent. An `fstat` size over
`len(expected)` refuses before reading; growth after that stat is caught by
the extra byte. Either means `concurrent_write`, because a longer file cannot
match the expected bytes. `_ReadLimitExceeded` remains a `ValueError` for
ordinary bounded-read callers but lets publication distinguish growth from a
leaf that became a non-regular file, preserving that existing error behavior.
The bound applies to both note and raw-file publication, including an empty
incumbent, and leaves the final compare-to-rename race unchanged.

### Per tool: what it accepts, what it binds, what it reports

| tool / mode | `expected_hash` | binds | success reports `content_hash` |
| --- | --- | --- | --- |
| `edit_note` full replace / `replace_frontmatter` / `append` / `find` / `section` | optional | whole file | ✅ the bytes published |
| `edit_note(dry_run=True)` | optional | whole file | ❌ nothing was published |
| `set_frontmatter` | optional | whole file | ✅ the bytes published (a no-op reports none) |
| `create_note` | ⛔ `no_incumbent` | — | ✅ the bytes published |
| `write_file(overwrite=True)`, path present | optional | whole file | ✅ the bytes published |
| `write_file(overwrite=True)`, path absent | ⛔ `no_incumbent` when supplied | — | ✅ when unguarded and it creates |
| `write_file(overwrite=False)` | ⛔ `no_incumbent` | — | ✅ the bytes published |
| `move_note` | optional | the **source note's** bytes | ✅ the destination's — see the matrix |
| `delete_note` (both `permanent` values) | optional | whole file | ❌ nothing exists to hash |
| `delete_file` (both `permanent` values) | optional | whole file | ❌ nothing exists to hash |
| `import_from_url(overwrite=True)`, `request_upload(overwrite=True)` | ⛔ out of scope | — | — |

"⛔" is load-bearing: **the argument is accepted by the signature on every one of those tools** and answered with a typed refusal. A signature that rejected it would produce a protocol-level argument error instead of the contract — which is exactly why `create_note` takes the argument it can never honour, and why `create_note` evaluates it *before any filesystem work*.

**The reported hash is always the bytes the call actually published**, never the bytes it intended to publish. An intended-but-unpublished hash would hand the agent a token that binds nothing and make its next guarded write fail against bytes that were never written.

### `move_note`'s post-rename partial-success contract

A `rewrite_links=True` move publishes **twice** — the `renameat2`, then the moved note's own body rewrite — and the second can fail after the first has committed.

| case | reported `content_hash` |
| --- | --- |
| plain move (`rewrite_links=False`) | the moved bytes, unchanged from the source |
| the moved note's own rewrite **published** | the post-rewrite bytes at `to_path` |
| that rewrite **failed without observing a change** (I/O error, a stopped loop under a reassignment or a confirmation outage) | the **rename's** bytes — what is actually at `to_path` |
| that rewrite **lost the in-call conflict** (`concurrent_write`) | **none at all** |
| a **backlink source's** rewrite failed | unaffected: the moved note's, per the rows above |

The conflict row is the sharp one: the destination holds a third writer's bytes that this call never read, so the *rename's* hash is wrong too. The result omits the hash entirely and says the move completed, the link rewrite did not, and the destination must be re-read before it is written to.

**After a rename, nothing may claim that nothing was written.** A post-rename failure is a partial success, never a whole-call refusal, and `nothing_written: true` must not appear on it in any form — the move happened, and a caller told otherwise goes looking for a note that has already relocated. `_concurrent_write_refusal(…, nothing_written=None)` exists for exactly this. The moved note's own rewrite is identified by `write_target is dst_target`, not by a path comparison, because identity is exact and a name can repeat.

**A hash is reported only when the bytes can be bounded.** Where a tool would have to read a file back to report its hash and that file is over the tool's cap, the result omits the hash and *says why* rather than failing a call that already succeeded.

### The refusal codes, and the remedy each one carries

Every refusal is the shared shape from `src/services/refusals.py`: the tool's prose, then a **final, line-initial, single-line** `MCP-REFUSAL {…}` sentinel. Fields that do not apply are **absent**, never null. **No code carries a retry delay** — no interval makes a stale hash match, a malformed one canonical, or a file smaller than a cap — and each code's prose states the action that resolves *it*, because one generic "re-read and retry" would be wrong for three of the six.

| code | carries | the remedy its prose states |
| --- | --- | --- |
| `stale_precondition` | `path`, `current_hash`, `nothing_written` | re-read, recompute from the current bytes, resend; the named hash is resendable if nothing else changes |
| `concurrent_write` | `path`, `nothing_written` (**absent** after a rename) | the file changed *during* the call, so no pre-call hash can be valid: re-read and retry |
| `no_incumbent` | `path`, `nothing_written` | there is nothing to guard here — **call again without `expected_hash`** |
| `malformed_precondition` | `path`, `nothing_written` | the canonical form is `sha256:<64 lowercase hex>`, and where a valid one comes from |
| `precondition_unavailable` | `path`, `cap_name`, `cap_bytes`, `nothing_written` | the cap and its value; raising it is an operator action, and the transfer download route is the way to fetch the bytes |
| `precondition_required` | `path`, `nothing_written`, `current_hash` **only where the tool had already read the incumbent** | this deployment requires a precondition; resend with `expected_hash` |

`concurrent_write`'s prose is **unchanged** — `File changed while editing: <name>` — with the sentinel appended. Every existing `in` / `startswith` assertion still holds; that is the additive rule, and it is what lets the two windows differ by code rather than by prose shape. A refusal carries **no note content**: no excerpt, no diff, no length. `path` is bounded as every other path-bearing message is.

**`WRITE_PRECONDITION_REQUIRED`** (a `Settings` boolean, default **false**) makes every enforceable tool refuse an unguarded call. It is a **deployment** decision, never a per-call one: an agent cannot turn it off, and a client that does not send hashes is broken deliberately and visibly rather than silently exposed. `create_note` and `write_file(overwrite=False)` are exempt — requiring a hash where none can exist would make creation impossible. Under required mode `move_note` and `delete_note` *do* read the incumbent, because that read is the only way to tell an over-cap file from a missing hash and the ladder ranks those in that order; having read, their refusal carries `current_hash` too.

### Residuals, declared

| # | limitation | why it is accepted |
| --- | --- | --- |
| L1 | The precondition is optimistic, not linearizable. A writer landing between the compare and the rename is still overwritten; a delete or a move has no `expected=` analogue, so its window is compare → `renameat2`. For `move_note` concretely: `expected_hash` is compared at preflight, the rename pins inode identity but does not compare the bytes again, so an in-place edit after that comparison is still moved — and the `move_note` description says so in its lead (#343), because it limits what the precondition buys at call time. | No syscall offers compare-and-swap on a rename. The #59 residual, narrowed rather than widened. |
| L3 | `move_note(rewrite_links=True)` binds only the moved note; the backlink sources it rewrites are unbound, and the refusal prose says so. | The caller never read them. Each source's own rewrite still goes through `expected=`, so a concurrent edit yields the existing partial-success report naming it. |
| L6 | `notes_metadata.content_hash` and the wire `content_hash` stay two different digests of one note. | Redefining the column would mark every CRLF note changed and re-embed the vault. Canonical-only input makes handing one where the other belongs a `malformed_precondition` rather than a confusing mismatch. |
| L10 | "Nothing was written" excludes the call's own `usage_logs` row, written for a refusal exactly as for any other call. `expected_hash` is in the logged parameter list of every tool that accepts it. | That row is the audit trail; suppressing it would hide precisely the calls an operator investigating a lost update needs. The guarantee is about the vault and the derived index. |
| L11 | Backward compatibility is claimed for **mutation and conflict semantics only**. Success strings changed: every publishing write now appends its `content_hash`, and `move_note`'s reports the destination's. Refusal prose is unchanged; the sentinel is appended to it. | Result strings are prose that has never been a contract, and the new field is additive at the end. Stated so nobody reads "no client is broken" as covering exact output text. |
| L15 | A `rewrite_links=True` move whose own rewrite loses the in-call conflict reports **no** hash, so the agent must re-read the destination before guarding its next write there. | The destination holds a third writer's bytes this call never read; any hash the server could name would be one it cannot stand behind. |
| L16 | A file over the tool's read cap cannot be guarded at all, and a successful call on one reports no `content_hash`. | Hashing is a linear read and the caps exist to bound exactly that. An **unguarded** call on such a file is unaffected — it behaves as it does today — so nothing that works now stops working. |

## File-access tools (non-markdown)
Raw read/write/browse of arbitrary vault files, distinct peers to the note tools (note tools stay markdown-only). Pure byte transport — no server-side PDF/text extraction, no embedding or indexing of non-markdown files.
- `read_file(path, encoding="auto", offset=0, limit=None, hash_only=False)` — `auto` resolves text-like MIME → text, image → inline MCP image content block (renders in-client), everything else → base64 string. `text` forces UTF-8 decode (errors on non-UTF-8); `base64` forces raw-bytes base64. Capped by `MAX_FILE_READ_BYTES` (default 10 MB), checked against on-disk size before reading. Text results are additionally bounded by `MAX_READ_RESPONSE_CHARS` and page via `offset`; base64 and image results are not windowed. Base64 reads are token-heavy — check size with `list_files` first.
- `write_file(path, content, encoding="base64", overwrite=False, expected_hash=None)` — `base64` decodes `content` to raw bytes; `text` writes UTF-8. No-clobber by default (`overwrite=True` to replace), auto-creates parent dirs, atomic via `vault.write_file`. Capped by `MAX_FILE_WRITE_BYTES` (default 25 MB) on decoded length — **except for a `.md` destination**, which is capped at `min(MAX_NOTE_BYTES, MAX_FILE_WRITE_BYTES)`; see "The `.md` cap follows the extension, not the tool" below.
- `list_files(folder=".", pattern="*", recursive=False, limit=200)` — `ls`-style: immediate children (subdirs + files) by default, each file with size + mtime; glob-filterable; capped at `limit` with a truncation note. `pattern` is refused over `MAX_LIST_PATTERN_CHARS` (1,024) — see "The `list_files` pattern cap" below.

- `delete_file(path, permanent=False, expected_hash=None)` — soft-deletes to `.trash/<YYYYMMDD-HHMMSS>-<basename>-<8 hex>` through the anchored helper; `permanent=True` unlinks. Refuses `.md` (pointing at `delete_note`), directories and symlinks. The `.md` refusal runs on the **canonical** final component, so `note.md/.`, `a//note.md` and `NOTE.MD` are refused too — the caller's string is not the path.

The base64 header and `hash_only=True` result carry the complete raw-byte
`content_hash`, with `path` encoded as a quoted JSON string so newlines and
colons in filenames cannot inject metadata fields. `hash_only` returns no
file content, follows encoding validation, and refuses any nonzero `offset`
or supplied `limit`; a valid encoding is otherwise irrelevant in this mode.
Text output stays unenveloped and image output stays an image.

Guarded raw overwrites pass the compared incumbent bytes as `expected=` to
`write_bytes_at`, preserving the separate in-call comparison. Unguarded
writes perform no incumbent read. Guarded raw deletes retain the beneath-root
parent descriptor from the bounded read through deletion, so a parent renamed
between those steps cannot redirect the deletion into its replacement.

`write_file` additionally goes through `validate_mutable_path`, so it refuses a symlinked final component the way the note tools do (see "Mutations act on the path as named" above) — `overwrite=True` cannot clobber a file through an alias. `read_file` and `list_files` still follow links.

All four enforce the same traversal guard and the same dot-dir guard (`is_hidden_path`, rejecting any path component starting with `.` — the indexer's visibility rule, keeping `.obsidian`/`.git`/`.trash`/`.smart-env` out of reach), but **not through the same validator**: `read_file` and `list_files` use `validate_visible_path` (which resolves, so links are followed), `write_file` uses `validate_mutable_path` (parent resolved, symlinked leaf refused), and `delete_file` canonicalises lexically and resolves through `vault_fs`'s beneath-root lookup. Vault helpers (`read_bytes`, `write_bytes`, `list_dir`, MIME classification) live in `src/services/vault.py`. MIME detection uses stdlib `mimetypes` plus a magic-byte sniff for PNG/JPEG/GIF/WebP. `read_file` is the first tool returning a non-`str` MCP content object.

### The `list_files` pattern cap (#204)

`list_dir` refuses a `pattern` longer than `MAX_LIST_PATTERN_CHARS` (1,024)
with a `ValueError` — the exception `list_files_impl` already maps to an
in-band refusal — and the message names the constant.

Two things about that check are load-bearing and must not be "tidied":

- **It runs before `fnmatch` is touched.** The cost is the compile itself.
  `fnmatch.translate` + `re.compile` is linear at ~10 µs/char (Python 3.12
  emits atomic groups, so there is no backtracking to cap), and it runs
  synchronously on the one event loop this server has: a 500 KB pattern was a
  5.4-second stall for every other tenant, and the transport body limit
  admitted about ten minutes of one. A cap applied after the compile caps
  nothing.
- **It runs before `validate_visible_path` and before `is_dir`.** An over-long
  pattern against a folder that does not exist must still be refused *for the
  pattern*. Told "Not a directory" instead, a caller fixes the folder and
  repeats the same stall with a valid one.

1,024 characters is far beyond any real glob and compiles in about 5 ms. A
separate wildcard-count cap would be redundant; running the walk in a thread
is defence in depth and is deliberately not part of this.

### The `.md` cap follows the extension, not the tool (#203)

Every *note*-writing path is capped at `MAX_NOTE_BYTES`. `write_file`, the
`PUT /transfer/upload` route and `import_from_url` were the exceptions,
because they are byte transport with no extension allowlist — so a 25 MiB
`.md` could be landed by a tool the note tools would have refused, and the
indexer then reads it as a note. All three now cap a `.md` destination
(case-insensitive) at

    min(MAX_NOTE_BYTES, MAX_FILE_WRITE_BYTES)

and the refusal **names the limit that applied** — `MAX_NOTE_BYTES` or
`MAX_FILE_WRITE_BYTES`. The smaller of the two, so an operator who lowers
`MAX_FILE_WRITE_BYTES` below 10 MiB is not surprised by a *more* permissive
markdown limit; and named, because a caller told only "max 10,485,760" cannot
tell which knob to reach for. Non-markdown destinations keep
`MAX_FILE_WRITE_BYTES` unchanged. `src/mcp_server/tools.py:_write_cap_for` is
the one place that decides; the transfer route applies the same bound where it
applies the stream cap, so an oversized `.md` upload aborts with 413 at cap+1
exactly as an oversized file does.

## Three kinds of size cap — don't confuse them

There are **byte** caps, a **character** cap, a **transport** cap and a process-wide **body budget**, and they protect different things:

- `MAX_FILE_READ_BYTES` / `MAX_FILE_WRITE_BYTES` bound what the **server** reads into or writes out of memory. They refuse the operation.
- `MAX_READ_RESPONSE_CHARS` (default 40,000 ≈ 10K tokens) bounds what `read_note` / `read_file` **return to the caller**, whose context the result consumes. It truncates rather than refusing. For `read_note` the budget is **per field, not per response**: `content` gets the cap, the heading `outline` gets its own equal budget, and the metadata fields share a third — so a truncated whole-note read can carry several capped components, which is why the description tells the agent to read one section with `section=` rather than page a large note.
- `hybrid_search` (#354) is bounded by `MAX_READ_RESPONSE_CHARS` **as a whole response, on rendered length** (after JSON-literal escaping, where a control character costs six): the header (≤ 405 since #389), the keyword-only footer and the cap footer (each ≤ 75) are reserved, rows are dropped **whole** from the end with the omitted count stated, and a first row that does not fit is abbreviated in a fixed, labelled order (tags, preview, then a 40–45-rendered-character cut of title and path) so the page always makes progress; at the 1,000-character floor the floor sum is 995 (#389's header and #391's longest `matched_in`). No cut splits an escape. See [search](search.md), "Hybrid search (#354)".
- The MCP streamable-HTTP **request body limit** bounds what the transport accepts at all, before any tool runs. It is derived, not configured: `max(2 × MAX_FILE_WRITE_BYTES, 6 × MAX_NOTE_BYTES) + 1 MiB` (61 MiB with the defaults), passed to `FastMCP(max_request_body_size=)` from `Settings.mcp_max_request_body_bytes`. The SDK's own default is 4 MiB, which would silently reject writes far below our documented 25 MB cap. The formula guarantees — for a *canonical* envelope, i.e. JSON-RPC framing plus non-content arguments under 1 MiB — that a base64 `write_file` at the cap (base64 is `4·⌈n/3⌉ ≤ 2n + 2`) and any note write up to `MAX_NOTE_BYTES` (JSON escaping expands a byte at most 6×) always reach the tool, which then decides. Unsupported shapes are bounded by the transport with a bare HTTP 413 and no tool error: text-mode `write_file` whose escaping exceeds the limit (send base64 — always safe), an envelope over 1 MiB, and arguments that are large but discarded.
- The **body-memory budget** (#322) is the process-wide counterpart of that per-request limit: it bounds the *sum* of request bodies in flight across all `/mcp` requests, before the app reads a byte. Each authenticated POST reserves its declared `Content-Length` (the full per-request limit when unknown) against a budget derived from the container's memory (cgroup limit × 0.5 ÷ 8: 128 MiB of raw body on 2 GiB, one maximum write plus everything else), waits up to 15 s if it does not fit, and is otherwise answered with a transport 429 `code: body_memory`. It does not change the per-request limit, and startup refuses a container too small to admit one maximum body. See [rate limits](rate-limits.md).

**An argument that is not UTF-8 never reaches a tool body.** `_tracked` screens
every bound argument — strings, and an **iterative, depth-unlimited** walk into
list and mapping arguments like `set_frontmatter(updates=…)` — and refuses the
call with
`_UNENCODABLE_ARG_MARKER` in `usage_logs`, distinct from the vault markers so an
operator can tell "this credential has no vault" from "this client is emitting
bad JSON escapes". The refusal names the parameter and never repeats the value,
which is the point: the value is precisely the one that cannot be encoded into
the response carrying the complaint.

The screen sits in the shared decorator rather than in each tool because
auditing interpolations one at a time is how this class stayed open for two
audit rounds. `read_note`'s `path` and `section` were closed individually first;
the very next review found `edit_note(section=…)` — the shared resolver's
not-found listing quotes the selector straight back — and `edit_note(find=…)`
beside it. Anything a future tool accepts is covered by construction. `path` is
*also* refused at the vault layer (`validate_path`, `_mutable_parts`), because a
path that is not UTF-8 cannot name a file and that is true regardless of which
decorator ran.

**The walk had a six-level depth cap and that was a bug, not a bound.**
`{"deep": [[[[[["\ud800"]]]]]]}` walked past it and the value was written to
the note. It is an explicit stack now, with no depth constant: total argument
size is already bounded by the transport's request-body limit, so depth was the
only unbounded axis and a loop removes it. Visited containers are skipped, so a
self-referential argument (impossible over the wire, reachable from an
in-process caller) terminates.

**Every note write tool caps its own result.** `create_note`, `edit_note` (all modes, `dry_run` included), and `set_frontmatter` refuse a result over `MAX_NOTE_BYTES` with a tool-level error and no write, via `_note_size_error()` in `tools.py`. That is what keeps the tool, not the transport, in charge of every supported write — the transport limit sits deliberately above every tool cap. `MAX_NOTE_BYTES` lives in `src/config.py` (not `tools.py`) because the transport formula needs it.

**Precisely: it is a per-component budget, not a single ceiling on the whole response.** Since #149 `read_note` returns fields, and each note-controlled field carries its own budget:

| field | budget |
| --- | --- |
| `content` | `MAX_READ_RESPONSE_CHARS`, lowered by `limit`, windowed by `_window()` |
| `outline` | its own independent `MAX_READ_RESPONSE_CHARS` (also lowered by `limit`), measured over the **serialized** outline object |
| `title`, `tags`, `frontmatter_yaml` + its JSON view, `heading` | one shared **metadata budget**, `MAX_READ_RESPONSE_CHARS` and *not* lowered by `limit` — `limit` is documented as bounding returned content, and letting `limit=1` silently strip a note's title made a cheap probe useless |
| `path` | none needed: it is returned **exactly**, bounded instead at admission by `vault.MAX_PATH_CHARS` (1,024, matching `notes_metadata.file_path`) and by `vault.is_encodable` (a path that is not UTF-8 cannot name a file, and cannot be serialized into the response either) |
| `content_hash` | none needed either: server-controlled and **fixed at 71 characters** (`sha256:` + 64 lowercase hex), so it is a constant allocation beside `path` in the arithmetic below. It is deliberately **outside** the metadata budget and **outside the drop order** — dropping the precondition token would silently disable the precondition on exactly the notes big enough to be worth guarding (#205, D6) |
| `error`, `notice` | fixed server prose plus bounded interpolations only — the path (1,024) and the section selector (`_NOTICE_SELECTOR_MAX`); the whole `error` string is additionally cut to the metadata budget |

**The worst-case serialized response**, stated for the new shape: `(content cap + outline budget + metadata budget + the fixed `path` and `content_hash` allocations and prose) × 2` for the structured-content-plus-text-block duplication `× up to 6` for JSON string escaping of note-controlled text (`\u0001` is six characters for one). At the 40,000 default that is roughly 1.4 M characters in the pathological case — a note whose body is 40,000 control characters *and* whose frontmatter is over-budget *and* which is heading-dense. The old "≈ `2 × cap`" figure was retired with the envelope. Every component must have a budget; if you add a fourth, give it one, and update this table, the worst case, and the end-to-end test in `tests/test_read_response_cap.py`.

**Why the metadata budget exists at all.** `read_note` goes through `read_file()`, which has no byte cap, so a note can carry a multi-megabyte frontmatter block above a one-character body: without a third budget the response is governed by the content cap and is still megabytes wide.

**Overflow drops a field WHOLE, in a fixed order, and reports it out of band.** The order is the lossy `frontmatter` JSON view (the raw block says everything it does), then `frontmatter_yaml`, then `tags`, then `heading`, then `title`. It is a **priority list, not an optimizer**: each step runs only if the remainder still does not fit, and it stops as soon as it does — so an oversized `title` costs the `heading` first, deterministically, rather than the server searching for the cheapest set to drop.

**Since #205 the metadata budget's worst case is reachable through `tags`, not `title`.** The shared title rule bounds `title` to 512 characters on every surface (design D10b/L13), so a title can no longer fill the budget on its own; a note with thousands of tags can. Any test that used to load the budget with a giant title has to use `tags` instead — the drop order is unchanged, only which field can plausibly overflow it. `content_hash` is never a candidate: it is a fixed 71-character server-controlled allocation outside this budget entirely.

**The shared title and tag rules are NUL-free, and a tag is bounded** (#308, D2). `vault.note_title` and `vault.extract_tags` are the one derivation behind `read_note`'s `title`/`tags`, `move_note` and the index, so they change together: U+0000 is removed from the title and from every tag (a YAML `"\0"` escape makes one from NUL-free bytes, and PostgreSQL `text` cannot hold it), and a tag whose UTF-8 encoding exceeds `MAX_TAG_BYTES` (1,024) is **dropped** (silently on the read path; the indexer logs one WARNING per note naming the path and sizes, never the tag) — `notes_metadata.tags` has a GIN index, and one key over ~2.7 KB fails the whole row. A dropped tag is absent from `read_note`'s `tags` exactly as from the index, rather than one surface showing what the other cannot hold. Neither rule touches the parsed frontmatter mapping: `read_note`'s frontmatter view and `set_frontmatter`'s re-serialisation still carry the escape and the long value, so setting an unrelated key never rewrites them.

**No field is ever cut short.** Not truncated in place, not elided, not replaced by an in-band marker — a shortened or marked value inside a note-controlled field is indistinguishable from note content, which is the forgery class #149 exists to end. That covers the two short fields where an in-place cut looks harmless: an earlier revision elided `heading` and `title`, and it also computed the heading's room from the *un-dropped* title, so an oversized title silently zeroed `heading` to `""` — a present-but-empty note-controlled field, colliding with this tool's own convention that `""` is an *answer* (an empty section body) rather than an absence. Both are gone; `tests/test_issue_149_read_note_framing.py` pins all five steps and the `""` case.

Every drop is reported in the server-controlled `metadata_omissions` list, naming the field, a stable reason code, and how to read the value anyway (the note's raw bytes). `frontmatter_yaml` in particular is dropped rather than cut because half a YAML block still parses: a truncated one is a *corrupt* block that looks valid.

Satisfying the byte caps says nothing about the response. A 3 MB note is well inside the 10 MB read cap and will still exhaust a context window — that is exactly how this bit us: `read_note` had no cap at all and returned a 3.4 M-char tool result, which the caller's inference provider rejected as "input exceeds the context window". `read_note` goes through `read_file()` in the vault service, not `read_bytes()`, so it never even had the byte cap.

**If you add a tool that returns file or note content, it needs the character cap too.** `_window()` and `_capped_text()` in `tools.py` are the shared helpers.

Over-cap reads return the first window plus truncation **as data** — `truncated`, `offset`, `next_offset` (absent at the end), `total_chars` — a server-authored `notice` carrying the guidance prose, and, for a whole-note read, the `outline` object. `limit` may lower the cap for one call but never raise it; raising is an operator decision via the env var.

## Section addressing

`read_note(section=…)` and `edit_note(section=…)` share one resolver in `src/services/vault.py`, so a selector names the same section for both. Three forms:

1. Ordinal — `"#7"`, the 7th ATX heading in document order, 1-based. Checked **first**.
2. Path-style chain — `"Parent/Child"`, ancestors outermost-first. A selector containing `/` never takes the ordinal branch.
3. Exact heading text — `"Tasks"`.

The ordinal exists because **path-style cannot disambiguate duplicate siblings**: two `## Report.xlsx` under the same parent share every ancestor, so no chain separates them. Bulk-extraction notes are full of these.

**A bare `#N` always wins over a heading literally titled `#N` — don't "fix" this by preferring text.** The outline we emit on truncation advertises ordinals as the reliable selector; if note content could shadow one, the section we just told the caller to fetch by `#2` would be unreachable by `#2`. Text-first was the original implementation and pre-merge review caught it. The literal heading loses nothing: it stays reachable by the path form (`Parent/#2`) and by its own ordinal, so under ordinal-first every section is addressable, which is not true the other way round.

Ambiguity stays an error that names the resolving ordinals; it never silently picks the first match (that is how an agent edits the wrong section and reports success).

Helpers: `_resolve_section_index` (selector → index), `_section_body_span` (index → body span), `extract_section_parts` (heading line and body **separately** — what `read_note` returns as its `heading` and `content` fields), `extract_section` (the same two concatenated, for callers that want one string), `replace_section` (body only, for writes), `outline_sections` (depth/text/size/ordinal per section).

**The chunker is a consumer of `_scan_headings` (#355).** `embed_note`
splits a note at the headings this scanner finds, over the same
frontmatter-stripped body, and records each chunk's ordinal so
`semantic_search` / `find_related` can print `§ "…" (#N)` and the agent can
call `read_note(path, section="#N")`. The guarantee is **containment**: a
chunk with ordinal N is a substring of section N's body (as `read_note`
returns it) with the whole-body fence spans removed — the chunk covers only
heading N's own text, while the section also holds its subsections. **A change
to the heading scan (or to `_section_body_span`'s body-start step) is now also
a `CHUNKING_VERSION` bump** in `src/services/embeddings.py`, or every stored
ordinal silently names the wrong section.

**Selector parity is about resolution on writes this tool admits, not about
admission.** Two shapes read fine by section and refuse every section write —
a defective frontmatter block, and the unmatched indented fence opener below.
Both docstring layers say so; do not restore the unqualified "a selector that
names a section for reading names the same section for writing".

### The fence grammar every consumer shares (#150)

`_scan_headings` scans `mask_code(text)`, so **what counts as fenced code is
what decides which lines are headings** — and therefore which sections exist,
which ordinals they carry, and what a section write replaces. That grammar
lives in one place, `src/services/links.py`, and is the `code-masking`
capability (`openspec/specs/code-masking/spec.md`). Its consumers are heading
resolution, `extract_links`, `extract_tags`, `move_note` link rewriting, and
`clean_for_embedding`. **No consumer may carry a private grammar.**
`clean_for_embedding` did, and the two disagreed: semantic search embedded code
the masker hid.

The pinned CommonMark subset, in one place so a future widening has something
to be checked against:

- **Opener** — 0–3 leading U+0020 spaces, a run of ≥3 backticks or ≥3 tildes,
  an info string. A backtick fence's info string may not contain a backtick, so
  a one-line `` ```code``` `` inline span never opens a block.
- **Closer** — 0–3 leading spaces, a run of the **same character at least as
  long as the opener's**, then nothing but U+0020 / U+0009. A shorter run does
  not close; the other fence character does not close; an NBSP after the run
  does not close.
- **Span** — the opening line's first character through the closing line's last
  character, **excluding the closing line's terminator**. Masking is a
  same-length substitution and the heading pattern matches only at a line
  start, so swallowing that terminator would leave an immediately following
  heading with no line boundary in front of it and hide it from the read and
  write sides alike. Terminators *inside* the span are masked like anything
  else. This is the rule that keeps `# B` a heading in
  ``` `# A\n```\n# Hidden\n```\n# B\n` ```.
- **Unterminated at column zero** — masks to end of note; a document is
  CommonMark's outermost container.
- **Unterminated, indented 1–3 spaces** — **not a fence**, and reported to the
  caller instead. See the refusal below.
- **Terminators** — LF, CRLF as a unit, or a lone CR, matching the partition
  and the heading scan.
- **Frontmatter** — a valid line-1 block is opaque to fence recognition, and
  the partition runs **at most once per note**. The recognizer therefore takes
  its context explicitly: `FULL_NOTE` discovers and skips the block,
  `BODY` scans from character zero and never re-partitions. Both mistakes are
  real: `BODY` on a raw note lets a fence-shaped YAML scalar swallow the body
  for `move_note`'s rewriter; `FULL_NOTE` on a stripped body eats a
  mapping-shaped body prefix as a phantom second block, hiding an unmatched
  opener from the refusal that must fire on it. **At most once** is enforced by
  handing the recognizer already-partitioned text wherever the caller has it:
  `extract_tags` takes the **body**, not the raw note — it is already holding
  the parsed mapping, so a `#` inside a *valid* block is structured data rather
  than an inline tag — and `move_note`'s preflight takes one `FULL_NOTE` scan
  per source and passes it to the rewriter via `apply_fence_mask` instead of
  masking the same bytes a second time.

Deliberate divergences, kept: container blocks are not parsed, so a *matched*
fence's extent is computed flat even when its opener sits in a list item;
4+-space indented code blocks are not masked; ATX headings stay column-zero
only; inline-code masking remains a single-line approximation that never
crosses a terminator.

A single `(?s)` regex cannot express "closer at least as long as the opener"
or the indented-unterminated exclusion. The widened regex that tried is exactly
what hid this bug class, so the recognizer is a line scanner whose clauses can
be audited one at a time. `tests/test_issue_150_fence_grammar.py` is one case
per spec scenario, with exact span offsets.

**Two refusals, both naming the opener and writing nothing.** An indented
opener with no closer is the one shape the flat grammar genuinely cannot
decide: under CommonMark the block may end where an enclosing list item does,
so any flat reading either splits a code block or extends a section over real
content, and fabricating an end-of-note extent would let one stray line swallow
every later section — a *new* destructive class, worse than the one this
grammar closes.

- `edit_note(section=…)` refuses such a note, naming the opener's line and
  character position (re-based onto the whole file when the note carries a
  frontmatter block, since that is the only coordinate the caller can act on).
- `move_note(rewrite_links=True)` preflights **every** source it would rewrite,
  the moved note's own body included, and refuses the whole move **before the
  rename**, naming each offending source. Rewriting mutates note text, and a
  link under such an opener may be inside a list item's code block.
  `rewrite_links=False` is unaffected and is the way to move such a note.

`move_note(rewrite_links=True)` also refuses, before the rename and naming the
source, when one source plans two rewrites over **overlapping spans** — a
wikilink to the moved note sitting inside a markdown link's anchor that also
names it. That note has no correct rewritten form; see the splice section
below.

`move_note(rewrite_links=True)` carries a **third**, unrelated refusal from the
same change: it aborts while any note in the caller's owner scope still carries
a stale `extraction_version`, because its rewrite-source inventory is
`note_links` and a stale-grammar extraction may have omitted rows. That one is
transitional and clears itself — see
[the transition window](indexing-and-embeddings.md#the-transition-window-two-controls-150).

Reads stay asymmetric on purpose, the same doctrine as defective frontmatter:
`read_note(section=…)` and the truncation outline keep resolving under the
not-a-fence reading, because a read destroys nothing. **The guarantee on such
a note is the refusal, not the round trip.**

**The declared re-addressing break.** Widening the masker changes which lines
are headings, so on a note containing a newly recognised shape — an indented
opener or closer, a longer closer, an unterminated column-zero fence — `#N`
ordinals emitted before #150 may shift and previously-selectable sections
disappear. Accepted, and small: the heading that vanishes was inside code, and
writing to it was already destructive (that is issue #150). Outlines are
per-response, so the exposure is an agent holding a pre-deploy outline.
`tests/test_issue_140_section_round_trip.py` keeps the pre-#150 bytes beside
the current ones for the two shapes #140 froze as out of scope.

Derived state does not heal on its own — the bytes on disk are unchanged, so
`content_hash` cannot see the grammar move. See the `extraction_version`
mechanism in
[indexing and embeddings](indexing-and-embeddings.md#re-deriving-after-a-grammar-change-150).

### The task grammar rides on the fence grammar (#350)

`src/services/tasks.py` is the fourth consumer of the shared mask (after
links, tags and headings). A line is a checkbox task when the **masked** line
starts with optional `>` prefixes, any indentation, a bullet or ordered marker,
horizontal whitespace and `[c]` — `c` one code point, U+0020 or non-whitespace
other than `[`/`]` — followed by whitespace or the end of the line; the pattern
is possessive and anchored at each line start, so a 10 MiB `> > - [` body is
linear. **The #218 rule, for tasks**: the original and masked text must be equal
from the line start through the closing `]`, so a marker decided by masking
(`` `- [ ]` `` as inline code, a span inside a fence) is not a task, while inline
code *after* the marker leaves the task intact. Fields are read from the masked
text too, so `` `📅 2026-01-01` `` documented in inline code is not a due date.
Tags reuse `vault.INLINE_TAG_RE` and headings `vault._ATX_HEADING_RE` — imported,
never copied — so a task's tags and heading path can never disagree with the
note's own. A Tasks-plugin ```` ```tasks ```` query block is a fence like any
other and is never evaluated.

Accepted divergences (L1/L2): the flat fence grammar does not parse containers
or comments, so a checkbox inside an HTML comment, a `%% %%` comment or a fence
nested in a callout is listed; and a date signifier anywhere on the line counts
(last occurrence wins), where the plugin reads only trailing fields. Any change
here is an extraction-version bump, like the fence and link grammars.

### `list_tasks`: rendering and the cursor (#350)

The arguments, the id token, cursor version 2 and the bounds #428 added are in
"[Task tools (#428)](#task-tools-428)"; what follows is the #350 baseline they
extend.

- **What it reads**: `note_tasks` (migration 032), joined to `notes_metadata`
  for the path and the owner, never a file; see "Task extraction (#350)" in
  [indexing and embeddings](indexing-and-embeddings.md).
- **One server-authored line per task**: `- [c] `` `path` ``:line`, then any
  present dates, priority, the task's own tags, `under: <heading path>`, and
  `text:` last. Text, heading and tags pass through `_one_line` (every
  whitespace run, U+2028/9 and `\r` included, becomes one space), and the path
  is rendered with every whitespace character other than U+0020 escaped
  (`\n`, `\r`, `\t`, `\uXXXX`) and every literal backslash doubled, so it
  stays exact, injective and on one line — stricter
  than `keyword_search`, which renders paths raw (L9). A cut text reads
  `text (cut at 1000 chars):`, a capped tag list `— tags cut`.
- **The header is always there** and always states `shown`, `more` and three
  owner-scoped note counts — `not yet scanned for tasks` (`extraction_version
  < 4`), `tasks could not be indexed` (`tasks_failed`), `over the task cap`
  (`tasks_truncated`) — each even at zero (#200's rule), plus `tasks with cut
  tags` whenever `tags=` is given (conservative: tasks matching every other
  filter whose tags were cut, any of which might have carried the tag). When
  either of the first two is non-zero a closing `Incomplete list:` line says so.
  Echoed filters are display only, cut at 64 characters.
- **Bounded, with guaranteed progress.** The header (≤ 480) and the notice
  (≤ 85) are reserved first, then the footer (≤ 200), then rows are appended
  while each fits `MAX_READ_RESPONSE_CHARS`. A first row that does not fit is
  rendered **abbreviated** — dates and priority kept, tags and heading dropped
  with a note (`— tags cut` too when the stored tags were capped), text cut to
  the room, the path cut around `…` only when it alone cannot fit beside a
  40-character text reserve, the line ending `— abbreviated` — so every page
  with a match shows a row and its cursor advances, down to the 1,000-character
  minimum cap, where the worst case still shows at least 40 characters each of
  path and text.
- **The cursor** is base64url JSON over the caller's own values:
  `{"v":1,"o":…,"f":…,"d":…,"p" | "h":…,"l":…}`. `o` is 16 hex of
  SHA-256(`owner:<uid>` / `owner:null`) — bound to the owner scope, not the
  credential — and `f` 16 hex of the normalised filters (`limit` excluded); a
  cursor whose `o` or `f` differs from the call's is refused, which is what
  stops one tenant's boundary being applied to another's rows. `d` is never
  null: an undated boundary is `infinity`, bound as `'infinity'::date`, the same
  value the ORDER BY's `coalesce` produces, so the resume predicate
  `(coalesce(due,'infinity'::date), file_path, line) > (CAST(:d AS date),
  CAST(:p AS varchar), :l)` is never UNKNOWN. When the full form would not fit
  the remaining room or the 2,048-character argument cap (a long non-ASCII
  path), the compact form carries `h`, 32 hex of SHA-256 over the path's UTF-8,
  resolved inside the call's snapshot against the caller's own rows; no match,
  or more than one, is refused (L4). **No `notes_metadata.id` or other global
  sequence value appears in a cursor or a line** — a forged cursor with a valid
  `o` only moves its forger within their own rows, so it needs no MAC.
- **One snapshot.** The compact resolution, the counts and the page run in one
  `REPEATABLE READ, READ ONLY` transaction (#344's pattern), joined to
  `notes_metadata` under `_note_owner_predicate` in the join condition.

### The link grammar every link consumer shares (#180)

Four grammars parse links, and they must agree:

| Grammar | Where | Used by |
| --- | --- | --- |
| `_WIKILINK_RE` (regex), `scan_md_links()` | `src/services/links.py` | `extract_links` → `note_links`, `get_links`, `get_backlinks` |
| `_WIKILINK_REWRITE_RE` (regex), `scan_md_links(**MDLINK_REWRITE_FLAGS)` | `src/mcp_server/tools.py` | `move_note(rewrite_links=True)` |

**Every character class in all four is closed.** Not "the two that were
reported": an open class that can swallow the rest of a line before the tail
fails is quadratic, and closing only some of them moves the burn to the next
one. Measured at 40 KB before the fix, on the production host: `[[` 18 s,
`[[a#` 11.8 s, `[[a|` 4.9 s, `[a](` 3.6 s, `[a](x` 2.4 s — all of it on the
single event loop, inside the indexer, from a note any authenticated tenant
can write. The rules:

- **Wikilink target, anchor and alias exclude `[` and `]`** — Obsidian's link
  *syntax* forbids both inside `[[...]]`, so no well-formed wikilink changes.
- **Markdown link text excludes `[`** (it already excluded `]`).
- **Markdown hrefs cannot exclude brackets** — `[t](Foo [draft].md)` is a legal
  link to a legal filename; Obsidian forbids brackets in wikilink syntax, not
  in filenames. They are **length-bounded** instead, at `MDLINK_HREF_MAX`
  (2,048), which exceeds `MAX_PATH_CHARS` (1,024) plus any anchor.
- **Every quantifier is possessive** (`++`, `*+`), so no class can be
  re-entered by backtracking.

**The markdown half is a hand-written scanner, not a regex, and that is a
an availability fix rather than a style choice.** Closing the classes made the
markdown regex linear — but linear *with a 2,048× constant*, because every
`](` re-scanned up to 2 KiB looking for a `.md` that was not there: ~4.7 s per
512 KiB of `[a](`, so ≈ 90 s for a 10 MiB note, from a body any authenticated
tenant can write.

**`asyncio.to_thread` does not fix that, and it is important to know why.**
CPython releases the GIL *between* `re` steps, never inside one, and a scan
that matches nothing is a single step. So all 90 s ran with the GIL held and
every other tenant's request stopped dead anyway. Dispatching off the loop
bounds the stall at the longest single scan; **the linear scan time is the
real bound**, and shortening it is the actual fix.

`scan_md_links()` in `src/services/links.py` is that scanner. It reproduces
the two retired regexes exactly — they are kept as differential oracles and
fuzzed against it in `tests/test_asvs_mdlink_scanner.py` — while answering
every "where is the next `)` / newline / `>` / `.md#`" question from a
**monotone cursor**, so the total scanning is one forward pass rather than
O(n × 2048), and pruning the whole candidate loop on a `.md#`/`.md)`/`.md>`
tetragram prefilter. Measured after: **1 MiB of `[a](` in 0.8 ms and of
`[a](.md` in 2.9 ms**, against ~9.4 s for the first of those before. The
scanner's own worst case — a body dense in *both* `](` candidates and `.md`
tetragrams, where nothing can be pruned and each `](` costs one loop
iteration — is ~200 ms per MiB, and is pinned with its own ceiling in that
test file rather than left unmeasured. The n-versus-2n ratio benchmark
uses process CPU time so unrelated CI/agent scheduling does not look like
superlinear work (#244). Absolute DoS ceilings continue using wall time.

**The accepted differences**, enumerated and asserted in
`tests/test_asvs_link_grammar.py`, which is where any future change to this
grammar has to argue its case:

| Input | Before | Now |
| --- | --- | --- |
| `[[Note\|see [1]]]`, `[[Note#Sec [x]]]` | a row with a mangled alias/anchor | no row — **and `move_note(rewrite_links=True)` no longer rewrites it either** |
| `[[[Foo]]` | target `[Foo` | target `Foo` (the match starts at the second `[`) |
| `[a[b](x.md)` | `link_text` `[a[b](x.md)` | still a row to `x.md`; `link_text` is `[b](x.md)` |
| an href over 2,048 characters | a row | no row — it cannot name a note |

The first row's second half is the one accepted difference with a **write**
consequence, so it is spelled out rather than left to be inferred: the rewrite
grammar closed the same classes as extraction, so a link like
`[[Old#Results [draft]]]` is invisible to `move_note` as well as to the index.
Move `Old.md` and that link is left on disk still naming `Old`, with no
warning — the rewrite reports the number of links it changed, and this one was
never a candidate. Accepted because the open anchor and alias classes were two
of the five quadratic blowups (`[[a#` 11.8 s and `[[a|` 4.9 s at 40 KB),
because Obsidian's wikilink syntax forbids `[`/`]` inside `[[...]]` so nothing
well-formed is affected, and because the previous behaviour was not *correct*
either — it extracted the link with a mangled anchor and rewrote that. The
difference is that both halves now agree. **Do not close it by re-admitting
brackets into those classes**; the fix for a link that must survive a move is
to rename the anchor. Pinned in `tests/test_asvs_link_grammar.py`.

**Parity between the two grammars is a rule, not a coincidence.** A corpus of
single-line links is run through both in the same test, and both must accept
and reject the same members. Two divergences are **pre-existing** and
deliberately left alone, recorded in that test as known gaps rather than
silently inherited — closing either changes what `move_note` mutates, which
needs its own change and its own adversarial pass:

1. the rewrite scanner has no CommonMark `<href>` alternative, so
   `[a](<Old.md>)` is indexed but never rewritten;
2. its anchor class is `[^)]` where extraction's is `[^)\n]`, so a `#anchor`
   running past a line break is rewritable but not extractable.

Since both markdown halves are now one scanner, those two are its only two
keyword arguments — `angle=False` and `anchor_crosses_newlines=True`, spelled
once as `MDLINK_REWRITE_FLAGS` in `src/mcp_server/tools.py`. They were
reproduced rather than closed on purpose: healing either would make
`move_note` rewrite links it currently leaves broken, which is a change to
what a destructive tool mutates on disk and needs its own proposal and its own
adversarial pass. Keeping them exact is what makes the scanner swap a pure
performance change with an empty behaviour delta.

**Extraction is bounded per note** at `MAX_LINKS_PER_NOTE` (10,000), applied in
**document order** — the two extraction loops (wikilinks, then markdown links)
are merged by position before the cut, so a note with 20,000 wikilinks does not
lose every markdown link in the file. A capped note is a *declared*
degradation, not a skip: see the link cap in
[indexing and embeddings](indexing-and-embeddings.md).

**A link-grammar change has the same staleness mechanics as a fence-grammar
change.** The bytes on disk do not move, so `content_hash` cannot see it and
stale `note_links` rows would persist until each note is next edited. Bump
`CURRENT_EXTRACTION_VERSION` in the same change — and `move_note(rewrite_links=True)`
refuses until the re-derivation completes, which is the correct disposition.

`move_note`'s rewrite computation runs through `asyncio.to_thread`: it is a
pure function of a string, and a hub note's backlink sources are processed one
after another. That dispatch bounds the stall at the longest single scan step,
**not at zero** — see the GIL note above — which is why the scan itself had to
get fast.

**Both halves of the per-source work are dispatched, not just the rewrite.**
The preflight takes one `FULL_NOTE` fence scan per source and hands it to the
rewriter (`_scan_rewrite_source`); that scan is the *larger* half — a full pass
over up to `MAX_NOTE_BYTES`, 1.6–11.3 s per 10 MiB — and it originally ran on
the loop nine lines above the `to_thread` that dispatched the rewrite. Both go
through `to_thread`, and the dispatch test asserts both names: asserting only
`_rewrite_links_in_text` is what let the larger half sit on the loop.

**The splice that applies the rewrites is linear, and that is load-bearing.**
It used to be `out = out[:start] + replacement + out[end:]` per rewrite over a
descending sort — a fresh copy of the whole note per link. Measured on
`[[Old]] ` repeated: 0.072 s at 64 KiB, 0.176 s at 128 KiB, 0.723 s at 256 KiB,
5.315 s at 512 KiB. Clean O(n²), ≈ 35 minutes extrapolated to `MAX_NOTE_BYTES`
— **while holding `_MOVE_REWRITE_LOCK`**, so every other tenant's
link-rewriting move waits behind it. That is the same cross-tenant stall the
scanner work removed from the other half of the same function, reintroduced
after the scan finished. `_splice_rewrites` walks the spans once with a cursor
and joins once: 0.04 s for the 131,072 rewrites of a 1 MiB body, against ~25 s
for the retired shape.

The cursor walk is equivalent to any per-span splice **only while the spans do
not overlap**, and each scanner is already non-overlapping within itself. They
were believed unable to overlap *each other* — a markdown link's text class
excludes `[` and `]`, so no `[text](` can begin inside a wikilink span and run
past its `]]` — and that is wrong, because the markdown **anchor** class is
`[^)]`: `[x](Old.md#anchor[[Old]])` is one markdown link whose anchor contains
a whole wikilink, and a move of `Old.md` plans both. `_splice_rewrites`
therefore still *checks*, and an overlap is now a **refusal**
(`MoveRewriteOverlap`), handled by `_move_note_locked` exactly as
`MoveRewriteCapExceeded` is: the whole move aborts before the rename, naming
the source note.

It used to fall back to the retired reverse splice instead, on the theory that
the retired implementation defined the answer. It does not define a *correct*
one, which is the whole lesson of this hunk (#211): applying the inner
replacement first changes the string's length, so the outer one then splices
at a stale `end`. `[x](Old.md#anchor[[Old]])TAIL` came back as
`[x](N.md#anchor[[Old]])IL` — two characters eaten past the end of the link,
reported as two successful rewrites. A fallback that produces *some* bytes is
worse than a refusal whenever nobody can say those bytes are right. The
equality of the cursor walk with the retired splice is still tested as an
oracle over a randomized corpus of non-overlapping spans; the overlap path is
tested both through the splice directly and through `move_note` end to end,
where the assertion is that nothing was renamed and nothing was written.

**The recognizers read the masked copy; every byte written back is sliced from
the unmasked note (#211).** The two scans run over `apply_fence_mask(content,
…)` because a link inside a fence or inside backticks is text *about* a link
and must not be rewritten — that is the whole reason the mask exists. But the
replacement text is spliced into `content`, and it used to be assembled from
pieces read off the mask: the wikilink `rest` (`#anchor|alias`) and the
markdown link's text and anchor. Inline code inside any of those is a run of
spaces in the mask, so ``See [the `foo` option](Old.md)`` was published as
`See [the       option](New.md)` — a silent destructive write on an ordinary
note, on the path whose entire job is to leave everything except the target
alone. The fix is the same property the masker already promises everywhere
else: masking is a **same-length** substitution, so a span found in the masked
copy indexes the identical region of `content`, and the rewriter re-slices
`rest`, `text` and `anchor` out of `content` at that span
(`MdLinkMatch.text_start` / `anchor_start` exist for exactly this). What the
recognizers *see* is unchanged. Anything later added to the replacement — a
new alias form, a title, a display component — takes its bytes from `content`
too, never from `masked`.

**And a candidate whose deciding span carries masked bytes is skipped.** The
same bug has a second half, on the read side of the same loop: *which* links
get rewritten was still decided from the masked wikilink target and markdown
href, where the filler is spaces. ``[[`x`Old]]`` reached `resolve_target` as
`"   Old"`, stripped to `Old`, and a move of `Old.md` published `[[New]]` over
a link that named a different note — the destructive write again, this time on
a link the author never pointed at the moved note. So each candidate's target
or href span is compared between `masked` and `content` first
(`MdLinkMatch.href_start` is there for the markdown half), and a difference
skips it. Not "unmask it and resolve that": the mask exists because this server
does not know what the hidden bytes mean, and on a destructive path the safe
answer is to leave the link exactly as written. **Extraction is deliberately
NOT changed to match** — it records a slightly wrong target for such a link,
which is a graph inaccuracy the reindex can correct, not bytes lost from a
note; changing it would need a `CURRENT_EXTRACTION_VERSION` bump and a full
re-derivation of every note's links.

**One source's rewrites are bounded at `MAX_LINKS_PER_NOTE`, and over the cap
is a refusal.** The read side has always been bounded — extraction stops at
10,000 links — and the write side was not, so a 10 MiB note of `[[Old]] `
planned ~1.7 million rewrites in a single source. Refused rather than
truncated, and refused *before the rename*, the same disposition as the
`MAX_NOTE_BYTES` per-source and `MAX_MOVE_REWRITE_BYTES` aggregate preflights:
rewriting the first N and stopping leaves the remainder pointing at the path
the move just vacated, and reports the move as a success. The error names the
source and the cap so the agent knows which note to split. Note that the cap
does **not** make the splice's linearity redundant — 10,000 rewrites of a
10 MiB note is still 100 GB of copying under the old shape.

### Where a section's body begins, and what a section write destroys (#140)

**A section's body begins at the first byte of the line immediately after the
heading line, and ends immediately before the next heading of equal-or-shallower
depth, or at end of file.** At most one terminator (LF, CRLF as a unit, or a
lone CR) separates the two; a heading at EOF with no terminator has an empty
body. There is no third region: no whitespace, no blank line, and no fenced
code block sits between the heading line and the body. `extract_section`
returns the heading line, its terminator, and exactly the span `replace_section`
writes — by construction, not by coincidence — and `extract_section_parts`
returns those two halves apart, which is what `read_note` puts in `heading` and
`content` (#149).

Before #140 the two disagreed, and the gap was **readable but unwritable**:
whatever the heading regex's trailing `\s*` swallowed came back from a section
read and lay outside the section write's span, so an agent that read a section
and wrote it back duplicated it. Two symptoms, one cause — see the terminator
bullet above for the mechanism.

**The break this bought is declared, and it is destructive rather than
cosmetic.** A section write replaces the **whole body**, so content the caller
does not resend is **deleted**:

- A blank separator that used to survive is gone unless `content` carries it.
  `edit_note(section="Tasks", content="- x")` on `## Tasks\n\n- old\n` now
  writes `## Tasks\n- x\n`. The blank line is the caller's to send
  (`content="\n- x"`).
- **A fenced code block directly under the heading is deleted.** Given this
  note:

  ````markdown
  # A
  ```
  important
  ```
  old
  ````

  `edit_note(section="A", content="new")` previously kept the block and
  replaced only `old`; it now yields exactly `# A\nnew`. Leaving the block
  behind *was* the duplication bug, so replacing it is the fix — but a caller
  who does not round-trip loses content, and both `edit_note` docstrings say
  so in those words.

  Note the exact bytes: **no trailing newline**. `A` is the last heading, so
  there is no following heading to separate the new body from, and the
  trailing separator exists only to prevent that gluing (the rule
  `tests/test_issue_5_replace_section_eof_heading.py` has pinned since #5).
  #140's proposal, design and tasks originally rendered this example as
  `# A\nnew\n`; the extra terminator was an illustration slip, caught during
  implementation and corrected in the same change.
  `tests/test_issue_140_section_round_trip.py` pins the real bytes.

What bounds it: no note is rewritten until someone writes to that section, and
the read→modify→write path an agent actually takes comes out strictly better —
it now preserves what it used to duplicate.

**A separator newline is inserted only for a non-empty replacement body.**
Both insertions — one before the body when the retained prefix does not end in
a terminator (an EOF heading), one after it when a following heading would
otherwise be glued to it — are conditional on `new_body` being non-empty. They
used to be unconditional, which meant an *empty* section was not round-trip
stable even with the regex fixed: `# A\n# B\nb\n` gained a blank line and `# A`
gained a newline on every pass. Two consecutive headings are the commonest
degenerate shape in an outline-heavy note, so without this the headline
property was simply false. The non-empty behaviour is untouched and
`tests/test_issue_5_replace_section_eof_heading.py` pins it.

**What did NOT change, and why that made the narrowing admissible.** The
heading capture is `([^\r\n]+?)` with `.strip()` applied either way, so heading
depth, trimmed text, `line_start` and document order are bit-identical before
and after — and therefore so is every `#N` ordinal and every
`outline_sections` `size` (`body_end - line_start`; the change moves neither
endpoint). **No selector changes meaning; no existing note is re-addressed.**
`tests/test_issue_140_section_round_trip.py` pins this against explicit values
captured from the pre-change tree, not by comparing two regexes.

### The read→write round trip is field-based, because every textual one was forgeable (#149)

**`read_note` returns a structured result, not a rendered document**
(`ReadNoteResult` in `src/mcp_server/read_result.py`). The round trip is a
*field*:

- a section read's `content` **is** the body `edit_note(section=…)` replaces —
  the same `_section_body_span` computes both, via `extract_section_parts`;
- a complete, unwindowed whole-note read's `content` is the body
  `edit_note(path, content)` full replacement accepts;
- the matched heading line is its own `heading` field and is never part of
  `content`, which ends the old read-returns-heading / write-takes-body
  asymmetry an agent had to compensate for.

**No docstring may instruct a caller to extract the body from a rendered
response** — no "split on the separator", no "drop the first line". That
prohibition survives the fix, because the reason for it does. Here it is.

Before #149 `read_note` built every response as an envelope — `# <title>`,
`**Path:**`, optional `**Tags:**` and `**Frontmatter:**` — then `"\n---\n"`
and the selected content. The response's first line was the *title*, not the
heading: "strip the first line and write it back" makes an agent write
``**Path:** `n.md` `` into the note. The obvious repair, "split on the first
`\n---\n`", is also forgeable, because every component of that envelope is
note-controlled and a *valid* note can make one emit a line that mimics the
separator. Both reproduced during #140's audit:

| forged via | frontmatter | what the rule then extracts |
| --- | --- | --- |
| the title | `title: \|-` with a `---` line in the block scalar | ``**Path:** `n.md`…`` |
| a key | `"safe\n---\nforged": value` | `\n---\n# A\nold\n` |

Sanitising the named fields does not close the class — one audit round patched
the title, the next found the key — and collapsing terminators to make
components safe is itself lossy: the distinct paths `a\nb.md` and `a b.md`
would render identically, trading a destructive write for a silently wrong
read. Nor does a per-component invariant compose: a component whose value is
exactly `---` forges a separator the moment any future field is rendered alone
on a line. **The rejected alternative** was to keep the string and reversibly
escape each component, validating the composed envelope and refusing on
forgery: that is a permanent availability hole for notes that merely *contain*
`---` shapes, the escaping has to be specified and taught to agents, and the
validation is a denylist over renderings — the class this history says is
unclosable. JSON supplies the reversible escaping instead, at the protocol
layer, where nobody has to invent it.

Both forgeries are pinned end to end in
`tests/test_issue_149_read_note_framing.py`, including the write-back through
`edit_note(section=…)` that used to clobber the section.

**Three SDK realities shape the implementation** (MCP 1.29 FastMCP, verified in
the pinned wheel — `mcp/server/fastmcp/utilities/func_metadata.py`):

1. The text block is rendered from the **returned object**
   (`pydantic_core.to_json(result, fallback=str, indent=2)`) and
   `structuredContent` from the **validated dump**
   (`model_validate(result).model_dump(mode="json")`). So every value must be
   made JSON-safe *when the model is built* — never inside a serializer, or the
   two renderings diverge. A parity test pins them equal.
   **The text block is line-safe** (#442 part A, mcp 1.30.0). `pydantic_core.to_json`
   leaves U+0085, U+2028, U+2029, DEL and C1 raw, and `title` falls back to the
   filename stem, so a file name alone could put a standalone forged line into
   the text. `server.LineSafeJsonTextMetadata` (a `FuncMetadata` subclass that
   delegates to the SDK's `convert_result`) rewrites only the `TextContent.text`
   through `refusals.line_safe_text`, which writes that set, plus any
   surrogate code point, as `\uXXXX`. So
   `json.loads(text) == structuredContent` still holds, an ordinary result is
   byte-identical, and `structuredContent`, the output schema, the direct
   `call_tool` pair and usage classification are untouched (it runs after
   `_tracked`). It applies only to `LINE_SAFE_JSON_TEXT_TOOLS` (`read_note`,
   the one model-valued JSON text tool; the 31 string tools' text is prose and
   is left alone, and a test fails if the set drifts). It is installed
   unconditionally, not tied to `MCP_REJECT_UNKNOWN_ARGUMENTS`, and
   `_response_size` measures the escaped text. A note whose content really
   holds U+2028 now shows `\u2028` in the text block, with the same decoded
   value.
2. Optional pydantic fields serialize as `null`. `null` in `content` is not the
   same statement as no `content`, so the model's `_OmitNone` serializer drops
   `None` from both renderings. `""`, `[]` and `False` are answers and survive.
3. A result with `error` set is an MCP **success** (`isError=false`) — in-band
   errors are this server's application convention, unchanged from before. And
   `_tracked`'s admission-refusal path must return a typed
   `ReadNoteResult(error=…)` for this tool (via `_tracked(refusal_result=…)`):
   a bare string from a tool with an output schema fails FastMCP's output
   validation and reaches the agent as a *protocol* error instead of the
   in-band refusal the vault-root gate promises.

**Frontmatter twice, and only one of them is authoritative.** `frontmatter_yaml`
is the block's YAML source, fence lines excluded — content-lossless whenever
present, and dropped whole rather than cut under budget pressure. `frontmatter`
is a best-effort JSON view built by a depth-, node- and size-bounded,
cycle-safe walk, and it is **omitted entirely** (with the reason stated in
`metadata_omissions`) whenever it cannot be honest, because a *valid* YAML
block has shapes JSON does not:

- recursive aliases — `x: &X [*X]` loads into a self-referential list that
  crashes or hangs a naive walk;
- non-string keys — `1:` and `"1":` are two YAML keys and one JSON key, so
  rendering the view silently loses one of them;
- dates and timestamps — no JSON form, so they become ISO strings, which is
  lossy in the other direction;
- **values that will not become text** — two shapes, both *valid YAML*, both
  reachable from a note a user can save, and `vault.coerce_text` is the one
  predicate for both (see "The representability boundary" below for where it
  runs):
  - `title: "\uD800"` decodes to a lone surrogate: a valid Python `str`, not a
    Unicode scalar value, so it cannot be UTF-8-encoded. `pydantic_core`, which
    renders *both* halves of the MCP result, raises
    `PydanticSerializationError` on it — note-controlled frontmatter
    manufacturing a **protocol error**, a whole class above the in-band errors
    this tool promises. Reason code `unpaired_surrogate`.
  - `title: 0x<5000 hex digits>` is *constructed* by PyYAML without complaint
    — CPython's integer-string digit limit guards decimal parsing, not hex
    literals — and then `str()` on the value raises `ValueError`. Reason code
    `not_json_representable`.

  `frontmatter_yaml` is unaffected in both cases: in the file the value is
  ordinary text. `heading`, `content` and the outline's titles are slices of
  `Path.read_text(encoding="utf-8")`, which is strict, so they cannot carry a
  surrogate at all.

A partial view is never emitted: a caller cannot tell a pruned map from the
real one. **Mutation goes through `set_frontmatter`, or through the raw block
with `edit_note(find=…)` — never a round trip of the JSON view**, and all four
docstrings say so.

### The representability boundary: scrub once, at the parse (#149)

**`_partition_frontmatter` returns a mapping every consumer can carry.** The
scrub (`_scrub_frontmatter`) runs there, once per parse, and every reader of a
parsed block inherits it: `read_note`'s fields, `extract_tags`, the indexer's
`title` column and its JSONB `frontmatter` column, the control panel's note
viewer, `move_note`'s title refresh. A key whose value nothing can render is
**dropped**, and the loss is recorded on the diagnosis (`lossy`, keyed by the
top-level frontmatter key it happened under).

**Why the boundary and not the consumers.** Three review rounds closed this
class one consumer at a time and it came back each time: `read_note`'s fields,
then `edit_note`'s selector, then — in the same review — the indexer's
`_note_title`, JSONB serialization of `notes_metadata.frontmatter`, and
`extract_tags`' *scalar-string* `tags:` branch, which the previous round's fix
to its list branch had walked straight past. Screening per consumer is a list
you have to remember to add to. A predicate at the parse cannot be forgotten by
the next consumer, because the next consumer never sees the value. Both crashes
Codex reproduced are pinned in `tests/test_issue_149_read_note_framing.py`
against the *unmodified* indexer helpers, which is the check that the
inheritance is real.

**What it removes, and what it deliberately leaves.** It removes only what
*nothing* can render: a string that is not UTF-8-encodable, an integer whose
`str()` raises, a container that contains itself, and a subtree nested deeper
than `_SCRUB_MAX_DEPTH` (64). It does **not** unify how the renderable is
rendered — dates and non-string keys come through exactly as
PyYAML built them, because each consumer's own coercion of those is
load-bearing (an indexed frontmatter value is what
`keyword_search(frontmatter=…)` matches against, and `read_note`'s JSON view
ISO-formats a date where the indexer `str()`s it). Widening the scrub into a
normalizer would silently re-key the index.

**The walk is iterative, with an explicit stack**, so the walk itself cannot
blow the stack however deep the input goes. Total work is bounded by a node
budget derived from the block's own length (a YAML document of N characters
cannot construct more than N nodes), and the frame stack carries the ids on the
current descent, so `x: &X [*X]` is recognised as recursion rather than looped
on.

**Depth is bounded too, and it is a bound on the predicate, not on the walk.**
`_SCRUB_MAX_DEPTH` (64) exists because the consumers this boundary protects are
recursive and always will be: `indexer._jsonb_value`, `indexer._note_title`
(which delegates the rule to `vault.note_title`), `copy.deepcopy` and
`yaml.safe_dump` all descend a frontmatter value frame by frame. A structure deeper than they can descend is a structure *nothing can
render*, which is precisely what this scrub removes — reached structurally
instead of scalar by scalar, and reported as `excessive_depth`.

Getting this wrong once is instructive. **The node budget bounds size and says
nothing about depth**, and the two are independent axes. A 550 KB alias chain
(`a0: &a0 {k: 1}` / `a1: &a1 {n: *a0}` / …) parses cleanly — PyYAML composes
every `a<i>` at depth one, so its own composer never recurses even though the
constructed graph is thousands deep — passed the budget with a 1,045-deep
subtree intact, and came back `valid=True, lossy={}`. The indexer's JSONB
sanitiser (`_sanitize_value` then, `_jsonb_value` since #154 split the JSONB
question from the title question) raised `RecursionError` on every index pass,
forever, because nothing commits
and the content hash never advances: #126's failure mode, reached by a new
route. The empty loss record also walked straight through `set_frontmatter`'s
refusal, where `deepcopy` and `safe_dump` raised in turn.

**Do not fix that by converting the consumers to iterative walks.** That is
four rewrites and a standing obligation on the fifth consumer, against one
bound here that all of them inherit — the same argument that moved the whole
predicate to this boundary. 64 is generous for a real vault (Obsidian's own
frontmatter is flat; the deepest thing anyone writes by hand is a few levels of
nested mapping) and sits far below CPython's ~1,000-frame limit with room for
the several frames each consumer spends per level.

**Consequences that are not obvious:**

- A subtree past the depth bound is pruned at that point, so the levels above
  it survive and the note stays readable; only the tail nobody could render is
  gone.
- A container all of whose contents were dropped survives *pruned*
  (`{"nested": {}}`). That is the right answer for a consumer that only needs
  not to crash. It is also exactly why `read_note` omits its `frontmatter` JSON
  view for **any** loss anywhere in the block, however deep and under whatever
  unrelated key: a pruned mapping is indistinguishable from the real one, and
  this tool does not emit a partial view. `frontmatter_yaml` still carries the
  block verbatim.
- **`set_frontmatter` refuses a note whose block lost something**, by name,
  pointing at `edit_note(find=…)` or `replace_frontmatter=True`. It rewrites
  the block *from the parsed mapping*, so serializing the pruned one would
  delete those keys as a side effect of setting an unrelated one — a
  destructive write reported as a success. The refusal precedes the no-op check
  for the same reason D6 gives for the defective-block refusal. This is a
  deliberate behaviour change: `a: &A [*A]` notes used to accept a
  `set_frontmatter` and now do not, and
  `tests/test_issue_128_set_frontmatter_refusals.py` records why.
- Section writes and default full-replace are unaffected — neither goes through
  the mapping; both reattach `diagnosis.block` byte-identically.

**`frontmatter_yaml` is LF-normalized, not byte-exact — declared, not fixed.**
The read path hands the shared parser `Path.read_text()` output, which has
already applied universal-newline translation, so a CRLF or lone-CR block comes
back with LF terminators. It is the same residual a section body carries and it
has the same cause. Re-reading the file as bytes purely to serve one response
field would give `read_note` a *second* partition of the same note, which is
exactly what D3 exists to prevent, and the two could disagree. `edit_note` is
unaffected — it works from raw bytes and still reattaches a CRLF block
byte-identically — so the residual is a read-side rendering detail, stated in
both `read_note` docstrings.

**A block the parser refuses to load is a `yaml_error`, on both sides.**
`yaml.YAMLError` is not PyYAML's whole failure surface. Two shapes a user can
save escape it: `n: <6000 digits>` raises a bare `ValueError` from CPython's
integer-string digit limit, inside the *constructor*, and a few thousand nested
flow collections raise `RecursionError` out of the composer. Uncaught, both took
out `read_note` **and** every write path that diagnoses a block, on a note
nobody could then repair. `_partition_frontmatter` catches all three and
classifies them as `yaml_error` — the class that already means "the parser
refused this region" — so the consequences compose the way every other defect
does: the block stays in the body (the read still returns every byte of the
note, in `content`), section writes and `set_frontmatter` refuse by name with
the `replace_frontmatter=True` repair, and default full-replace rewrites the
file wholesale. **The rejected alternative** was to call such a block *valid*
with an empty mapping, so the read could still expose `frontmatter_yaml`: that
hands `set_frontmatter` a `{}` to merge into and `safe_dump` over the top of a
block it never parsed — a destructive write on a note whose only defect is that
it is large.

### Resolved residual: the masker's narrower-than-CommonMark fence grammar (#150)

This heading used to declare a live residual: `_FENCE_RE` recognised only a
column-zero opener closed by a run of exactly the same length, so an indented
or longer-closed fence was not masked and a heading inside it was selectable.
**#150 closed it** — see "The fence grammar every consumer shares" above for
the grammar that replaced it, the two write refusals, and the declared
re-addressing break the widening caused. Nothing here is a live constraint any
more; the history is kept only so the phrase #140's spec uses — "fenced code
block **as recognised by the shared masker**" — still has a referent.

### Declared residual: a section round trip normalises the body's terminators

Beside the whole-note newline residual #128 already declared: `read_note`
applies universal-newline translation before the caller ever sees a section,
while `edit_note` reads and rewrites raw bytes. A section round trip therefore
rewrites *that section's* terminators as LF and leaves everything else alone.
Measured, and pinned as bytes:

- `# A\r\nold\r\n# B\r\nkeep\r\n` → `# A\r\nold\n# B\r\nkeep\r\n`
- mixed endings, since the normalisation is per-terminator and not per-note:
  `# A\r\none\r\ntwo\nthree\r# B\rkeep\r` → `# A\r\none\ntwo\nthree\n# B\rkeep\r`

Content is preserved; bytes are not. Normalising on write would rewrite
terminators the caller never touched, so this is accepted rather than fixed:
the byte-identity guarantee is scoped to LF-bodied notes and both `edit_note`
docstrings say so.

## Change-feed events from the write tools (#351)

Every markdown publication a tool performs records one `note_events` row
through `change_feed.append_events`, attributed at call time with the
caller's `actor_kind` / `actor_label` (as written to `usage_logs`), its exact
principal (`("api_key", id)` or `("oauth", grant_id)`) and the server-authored
tool name. `create_note` → `created`; `edit_note`, `set_frontmatter` →
`modified`; `write_file`, `import_from_url` and `PUT /transfer/upload` on a
`.md` path (the indexer's rule: `.md`, no dot component) → `created` without
an incumbent, `modified` with one; `delete_note` → `deleted reason=removed`,
soft or permanent; `move_note` → `moved` plus one `modified` per backlink
source whose rewrite it actually published. `delete_file` refuses every
`.md` path, so it never records one. Each content event carries
`canonical_note_hash` of the bytes published (the streaming publishers hash
as the bytes pass), so the next pass can recognise the tool's own edit; bytes
that are not UTF-8 carry no hash and `reason=not_indexable`.

**Ordering and failure.** The event is recorded only after the confirmed
publication has returned — never between `_confirmed_publication`'s
confirming read and the write — and never for a refusal, a dry run or an
uncertain publication. `move_note` is the one tool that writes the database
for its mutation, so its `moved` event is inside that metadata transaction,
unbounded: a failure rolls the path update back and takes the existing "DB
update failed; reindex will reconcile" branch, and the pass then pairs the
move and records it `human/sync`. On that branch the link rewrites are
**stopped before any publication** and every planned source is reported
unrewritten: a rewrite of the moved note's own links would change its hash,
and the pass would then record `deleted` + `created` instead of the move. Every other tool appends in its own short
transaction (`record_tool_events`), bounded by the feed lock timeout, and
swallows every failure: the returned text, the `BodyOutcome` and the usage
classification are identical whether the event write succeeds, times out or
fails, and the next pass records the change unattributed (L6). A tool append
is bound to the root `_tracked` resolved for the call: under the feed lock
the helper re-reads the user's assignment and writes nothing (and logs
`change_feed_root_changed`) when it moved.

**Transfer uploads** are attributed to the principal that **minted** the
link and the actor the token row carries — the rule the write-bucket charge
at redemption already applies (owner decision 4) — with `tool =
"transfer_upload"`; the public route never consults `current_*`.

## `get_changes` (#351)

`get_changes(since, folder?, kinds?, by="any", limit=50)` returns the
caller's own events (total owner mapping on `note_events.user_id`) after an
`ev:<seq>` cursor (exclusive, exact) or at/after a UTC date/datetime
(approximate: `occurred_at` is a transaction's start), in seq order, in one
`REPEATABLE READ, READ ONLY` snapshot that also yields `last_seq` and the
retention watermark. `folder` matches `path` **or** `from_path` (a move out
of the folder is a change to it); `kinds` is a subset of the four note kinds;
`by` is `agents` (`source='mcp'`), `human` (`source='index'`), or `me` (the
caller's exact principal — a refreshed OAuth token is the same grant, a
second key of the same account is not; a principal-less call is refused).
`gap` and `reset` lines are never filtered out. `next_since` is the last
rendered seq on a full or character-cut page, otherwise the larger of the
scope's `last_seq` and the input cursor; a cursor above `last_seq` is refused
(another vault's, another deployment's, or rolled back by a restore).
`history_truncated: true` when the cursor is below `pruned_through_seq`, or a
date `since` is at or before `pruned_at` (conservative). `created` means
first seen at this path (L3); edits outside MCP are `human/sync` (L2).

## Task tools (#428)

Six tools work on markdown checkbox tasks: `list_tasks` (extended) and
`task_agenda` read the `note_tasks` index; `complete_task`, `update_task` and
`add_task` change one task line; `move_task` (#430) moves one task with the
lines under it (see "Moving a task (#430)"). Plain `- [ ]` checkboxes are complete tasks;
the Tasks-plugin emoji fields are optional and are read and written in the
plugin's format. The modules: `src/services/task_line.py` (the line anatomy
and the minimal editor, pure), `task_recurrence.py` (the closed grammar,
pure), `task_dates.py` (relative dates, pure), `task_write.py` (planning,
verification, the duplicate scan), `task_query.py` (listing and agenda SQL),
`task_settings.py`, `task_rule.py` (which checkboxes are tasks, #434; see
"The task rule (#434)" below), and `task_index.py` (the write-time refresh, described in
[indexing and embeddings](indexing-and-embeddings.md#the-write-time-task-refresh-428));
`src/mcp_server/task_render.py` renders. The full record is the `task-tools`
change under `openspec/`. What follows must not be silently reversed.

### The task id: a key over the uncut text, plus an ordinal suffix

`task_key = sha256(b"omcp-task-v1\x00" + full_text.encode("utf-8")).hexdigest()[:12]`,
where `full_text` is exactly what the extractor reads as the task's text:
everything after `]` and the following spaces or tabs, right-stripped, **not
cut at 1,000 characters**. The status marker, indentation, list marker and
blockquote prefix are excluded. Within one note, `key_count` is the number of
tasks sharing a key and `key_ordinal` this task's rank among them in document
order. The id is `<key>` when the count is 1, else `<key>.<i>of<n>`
(`^[0-9a-f]{12}(\.[1-9][0-9]{0,3}of[1-9][0-9]{0,3})?$`, at most 23
characters); `<key>.1of1` is accepted and means `<key>`. The extractor stores
all three (`note_tasks.task_key`, `key_ordinal`, `key_count`), so an id works
for text past the stored cut and the listing needs no window query.

- **The status is excluded**, so a retried `complete_task` on a task whose
  text did not change (done date off) answers `already_completed` rather than
  `task_not_found`. With the done date on, the text changes and the retry is
  `task_not_found`. Neither can complete twice.
- **Fields are included.** An id over the description alone would give two
  lines that differ only in their due date one key, and every date edit would
  move which of them is "first".
- **Why `path` + id**, not an index lookup or an opaque token: the id is
  verifiable against the bytes with no server state, and the path scopes
  collisions to one note, where 48 bits is ample and a collision only behaves
  like a duplicate. A token encoding a note id would leak a database-global
  identifier (the #350 round-2 lesson) and still could not prove the bytes are
  unchanged; a line number from the index may be stale.
- **Nothing is ever written into a note to identify a task.** Every write
  changes the line's text and so its id; the response returns the new one, and
  an id from an older listing answers `task_not_found` (L3).

### Resolution is bound to the bytes being replaced

Every write follows one order, and the order is the design:
`_require_write` → argument validation (the id grammar included) →
`expected_hash` syntax → `open_mutable` → `read_bytes_at` under the cap → the
`_precondition_error` ladder → UTF-8 decode → `tasks_from_note_text` (the one
definition the pass and the refresh also use; a truncated extraction is
`size_limit`, because the 5,000-task cap would make a count unverifiable) →
match the id → plan and verify (off the loop) → `_note_size_error` →
`dry_run` → `_confirmed_publication(… write_file_at(target, new,
expected=existing_bytes, …))` → refresh → change-feed event → response.

**No line number from the index or from an earlier read is trusted.** The plan
is computed from `existing_bytes`, and the rename is refused when the file no
longer holds those bytes (`concurrent_write`), so the bytes the id was
re-derived from are exactly the bytes replaced. A concurrent change elsewhere
in the note causes a refusal, never a lost edit. With `n` tasks in the current
bytes carrying the id's key:

| Id | `n` | Outcome |
| --- | --- | --- |
| suffixed, no `expected_hash` | any | `precondition_required`, before any read, in **every** mode |
| any | 0 | `task_not_found` |
| bare | 1 | resolves |
| bare | > 1 | `task_ambiguous`, listing the suffixed ids and their lines |
| suffixed `.<i>of<m>`, matching hash | `m ≠ n` | `task_changed` (unreachable while the hash matches; a belt) |
| suffixed `.<i>of<m>`, matching hash | `m = n` | the `i`-th |

**A suffixed id always needs `expected_hash`** (Codex spec review r1 #2). Two
identical lines can swap places, or one can be replaced, with the count
unchanged, and the ordinal would then silently name the other occurrence.
Bound to the whole-note hash the caller read, the ordinal is relative to
exactly those bytes. Listings do not print a hash: the index's `content_hash`
(canonical: newline-translated, NUL-stripped) is not the write ladder's
raw-byte `sha256:` token and differs for every CRLF note, so a caller acting
on a suffixed id calls `read_note` first (L18).

**Required mode** (`WRITE_PRECONDITION_REQUIRED=true`, owner decision
2026-11-10). For `complete_task` and `update_task` with a **bare** id, the
`(path, id)` pair satisfies the requirement. It is a content precondition on
the exact line replaced, re-derived from the bytes the rename is bound to, and
every other byte comes from the current file, so the stale-base overwrite the
mode exists to stop cannot happen. `add_task` removes no byte and is exempt. A
supplied hash is still compared (`stale_precondition`). Requiring a hash for
every task write was rejected: listings carry no file hash, so every write
would need a `read_note` for no safety gain.

**The conflict retry.** When publication reports an in-call conflict **and the
caller supplied no `expected_hash`**, the tool repeats everything from the read
(re-read, re-resolve, re-plan, re-verify, publish), at most **3 attempts** in
total (`TASK_WRITE_MAX_ATTEMPTS`), carrying nothing between attempts, then
refuses `concurrent_write` (L19). An agent closing three tasks of one note in
parallel is the ordinary case. With a hash there is no retry: the caller bound
a version, so a changed file is `stale_precondition` on the next read, and
suffixed ids always carry one. All attempts run inside one `_tracked` call
(the gates are passed once), and each takes its own `_confirmed_publication`.
Two parallel completions of the same task give one success and one
`already_completed` or `task_not_found`.

**The retry narrows nothing about the publish window.** The task tools publish
through the same `write_file_at(expected=existing_bytes)` as `edit_note`, so
the declared read-modify-write residual above ("optimistic, not
linearizable") applies to them unchanged: a writer landing between the
`expected=` comparison and the rename is still overwritten. The retry only
handles a conflict that comparison *did* see. This is the owner-declared
residual of the shared publish path, not a new one, and a reviewer
re-reporting it as a task-tool blocker is re-reporting that residual.

### Minimal one-line edits, and why the plugin's rebuild is not copied

The Tasks plugin re-serialises the whole line on every edit: fixed field
order, tags moved in front of the fields, rule text canonicalised
(`every weekend` becomes `every week`, which changes its meaning). The server
does none of that (supervisor ruling 1). "As the plugin would write it" means
semantically (the same dates, the same fields kept or dropped), never the same
bytes. A whole-line rebuild would reformat the user's line and make every
write a diff an agent cannot audit.

`task_line.py` parses the line as the plugin does (R§1.4 of the change's
plugin reference): a trailing block link, then up to 21 end-anchored field and
tag matches, form the **run**; what remains is the **description region**.
Operations are byte-exact outside the touched spans:

- a changed value replaces only its characters, keeping the signifier as
  written (`📆`, `🗓`, `⌛`, VS16) and its spacing;
- a removed field takes exactly one adjacent space with it;
- an added field goes into the run in the plugin's canonical order when the
  run is in that order, else at its end, always before a block link and the
  trailing whitespace;
- a tag is added at the end of the description region, and removed wherever
  it occurs, whole-tag and case-insensitively;
- a replaced description re-appends every tag of the old description that the
  new text dropped. Tags are conserved: only `remove_tags` removes one.

Prefix, gap, untouched tokens and their order, trailing whitespace (a hard
break) and the line terminator are preserved; a CRLF or lone-CR note is
untouched outside the edited content.

Refused `task_malformed` with nothing written, rather than picking a copy:
inline code inside the run; a field family the call touches that occurs twice
on the line; a touched family that occurs once but in the description region,
where the plugin would not read it and the extractor would; a non-calendar
date in a changed field, or in any date field of a recurring completion.
Picking one copy (the extractor's last-wins or the plugin's leftmost) would
silently diverge from one of the two readers (L2).

### Every plan is verified before publication

A plan is a list of line-span replacements and insertions, never a
regenerated note. Before `dry_run` or publication, `task_write.verify`
asserts that:

- every line other than the target is unchanged (content and terminator), and
  every insertion is a whole line at a line boundary;
- the target and any new line re-extract, through both the extractor and
  `task_line.parse`, with exactly the intended status, dates, priority, tags
  and recurrence, and are byte-identical to the original outside the intended
  tokens;
- every other task extracts identically (shifted only by the inserted lines),
  and no task appears or disappears beyond the declared ones;
- **no pre-existing line changes its owning task**, ownership being the
  uncapped continuation block below;
- the tag set is conserved;
- the frontmatter, every heading and every existing line's code mask are
  unchanged, and no inserted line lies inside code.

A note containing NUL is refused, and a result over the per-note task cap is
`size_limit`. A failed assertion is `task_malformed`. This is the last line of
defence and the strongest safety property here, pinned by a property test
over a corpus.

Before planning, every planner refuses `content_unsafe` (detail
`frontmatter_defect`, with `edit_note`'s prose) when line 1 is `---` and no
closing `---` follows or the YAML between is invalid: the same diagnosis
`edit_note(section=…)` uses. A note whose line 1 is a `---` thematic break
with no closer therefore cannot have its tasks written (L24).
`add_task(section=…)` also refuses an unmatched indented fence
(`unmatched_fence`).

**Caller text cannot smuggle structure.** A description (`text`) and a context
line must be one line of 1–1,000 characters after stripping, with no field
signifier, no `^block` suffix and no CR, LF, U+0085, U+2028 or U+2029.
Neither may hold an odd number of `%%`, an unpaired or nested `<!--` / `-->`,
or a run of three or more backticks or tildes. A context line also may not
begin with a list marker, a checkbox, a `#` heading marker or `>`. Each is
`invalid_argument`.

### Recurrence: a closed grammar, and nothing completes without its successor

`task_recurrence.py` uses the standard library only (`datetime`,
`calendar`). The plugin computes dates with rrule 2.8.1 (JavaScript), which no
Python port reproduces exactly, so the grammar is closed over **text
shapes**: an unrecognised rule is refused `recurrence_unsupported` and never
handed to a general parser (supervisor ruling 3). `N` is 2–999 with no
leading zero, names are full English, matching is ASCII case-insensitive, and
a trailing ` when done` anchors on the completion date.

| Shape | Next date after anchor `A` |
| --- | --- |
| `every day` / `every N days` | `A + 1` / `A + N` days |
| `every weekday` | first Monday–Friday after `A` |
| `every week` / `every N weeks` | `A + 7` / `A + 7N` days |
| `every week on D[, D…]` / `every D[, D…]` | first date after `A` on one of the weekdays |
| `every month` / `every N months` | `A` + N months, a missing day clamped to the month's last (2021-10-31 → 11-30 → 12-30) |
| `every month on the K` (`1st` … `31st`, correct suffix) | first date after `A` with day K; months without K are skipped |
| `every month on the last` | the last day of `A`'s month if after `A`, else of the next month |
| `every year` / `every N years` | the same month and day; `A` = February 29 is refused |
| `every M on the K` (K valid for M in every year) | first date after `A` that is M-K |

Refused until a golden table generated with rrule 2.8.1 admits them (owner
decision 2026-11-10, L7): `every N weeks on D…`, `every month on the last D`,
`the Kth D`, `the Kth last D`, `every N months on the …`, `every M and M on the
K and K`, `every weekend` (lossy), abbreviations, `every 1 day`, `for N
times`, `until`, and anything else. The reference date is due, else
scheduled, else start; the other two keep their whole-day offset from it.
Missed occurrences are not skipped (L8, mirrored on purpose). A task with no
date still gets its next line, with no dates.

**Nothing is completed without its next occurrence.** A rule outside the
grammar, a yearly rule on February 29, or a non-calendar reference date
(where the plugin would silently drop the rule and end the series) refuses the
whole completion with nothing written. The agent may clear the rule with
`update_task(clear=["recurrence"])` and then complete. `🏁 delete` is refused
`on_completion_unsupported`: the server never deletes a line implicitly.

The next line is a copy of the original line's **pre-completion bytes** with
`[ ]`, the shifted dates replaced in place, `✅`, `❌`, `🆔`, `⛔` and a trailing
`^block` removed, and `➕` set to today when `set_created_date` is on, else
removed. It is not canonicalised. With `next_recurrence_below` off (the
plugin's default) it goes above the completed line. With it on, it goes after
the completed task's **whole continuation block**, so the completed task keeps
its children; the plugin writes the two lines adjacently and hands the
children to the new occurrence (L17). Its terminator is the original line's
own; a last line without one takes the note's first terminator, else `\n`,
and an insertion at the end of a file with no final terminator keeps it
without one.

### `add_task`: placement and the uncapped continuation block

The line is `- [ ] <text>` followed by the given fields in the plugin's
canonical order (`#tags`, priority, `🔁`, `➕`, `🛫`, `⏳`, `📅`); the rule must be
in the grammar. The region is the `section` body (resolved by `edit_note`'s
selector, inheriting its refusals) or the whole body after the frontmatter.
The anchor is the region's last task line at indentation 0 after its
blockquote prefix (tab = 4).

- With an anchor, the line goes directly after the anchor's continuation block
  and copies its blockquote prefix and bullet. An ordered `N.` gives `N+1.`;
  later items are not renumbered and zero padding is not kept (L10, L25).
- With no anchor, it goes after the region's last non-blank line.
- In an empty region, it goes directly after the heading (or at body start).

It is never placed "at end of file" unless the region is the file, and the
tool never creates a note.

**The continuation block** is every following line that belongs to the task in
Markdown: a deeper blockquote, or the same blockquote prefix with greater
indentation, crossing blank lines while a later non-blank line still belongs.
**It is uncapped** (Codex spec review r1 #1, a BLOCKER): placement,
`append_context` and below-placed recurrence all scan it in full, so a ninth
continuation line can never be reparented. The 8-line / 600-character cap
applies only to the context that is stored and rendered (L15). A context line
copies the leading text of the task's first shallowest child item when there
is one, else the task's own lead plus a tab (when the task or the note nests
with tabs) or four spaces, and goes after the whole block.

### Duplicates are refused, similar tasks are listed

The description key is SHA-256 over the description region (fields and block
link removed, tags kept), NFC, `casefold()`, whitespace runs collapsed. An
open task with the same key **in the target note's current bytes** (always,
whatever the scope) or **in the index under the caller's default scope** is
`duplicate_task`, naming up to 5 matches, unless `allow_duplicate=true`. The
index side reflects the caller's own earlier task writes through the refresh;
a duplicate written since the last pass by `create_note`, an import, an
upload, a `move_note` link rewrite, or a generic write whose refresh did not
run can be missed (L14, narrowed by #432). Since #434 the index side and the similar-task scan see only tasks by
the caller's task rule (they go through `scope_clause`); the target-note side
does not (see "The task rule (#434)").

Similar tasks never block. The up to 8 longest terms of 2 or more code points
(not all digits) select candidates by `strpos` on `text_fold` in the default
scope, at most `TASK_SIMILAR_SCAN_MAX` (2,000) rows; a stopped scan says so. A
candidate is similar when the Jaccard index of the term sets is ≥ 0.5, or when
one set contains the other and the smaller holds at least 2 terms; the top 5
are listed in the response and the dry run. `pg_trgm` was rejected: it is not
installed, an extension would need the init scripts, and trigram similarity
misbehaves on short multilingual text.

### Every printed path goes through one escaper

Every note path the task tools print — `list_tasks` full and brief rows,
`task_agenda` rows, `add_task`'s similar-tasks list, refusal listings
(`task_ambiguous`, `duplicate_task`) and the write responses — goes through
one helper, `_escape_task_path` in `src/services/text_tokens.py`. Whitespace
other than U+0020 is shown as an escape (`\n`, `\r`, `\t`, `\uXXXX`), a
literal backslash is doubled, and a **backtick is escaped too** (as `\u0060`), so
the rendering is injective and stays on one line. **The backtick rule is
load-bearing.** The path sits in a backtick-delimited field, and a file name
can contain backticks (a web-clipped title is enough); printed raw, one could
close the field and forge a second path, line or id inside one row. Since
#428 a row is the handle the write tools act on, so a forged row is a write
aimed at another task. Found by the cross-family review. The write tools take
the **original** path as it is on disk, never the escaped display form: a
caller undoes the escapes when a row shows any.

### Refusal codes

New, in `refusals.TASK_CODES` (body-only, no retry interval): `task_not_found`,
`task_ambiguous`, `task_changed`, `already_completed`, `task_cancelled`
(reopen with `update_task(status="open")` first), `task_malformed`,
`recurrence_unsupported`, `on_completion_unsupported`, `duplicate_task`, and
`response_cap_too_small` (a read refusal of `list_tasks` and `task_agenda`).
Reused: `precondition_required` (a suffixed id without a hash, every mode),
`content_unsafe` (`frontmatter_defect`, `unmatched_fence`), `invalid_argument`
(also `update_task(status="done")`), `selector_unresolved`, `size_limit`,
`stale_precondition`, `malformed_precondition`, `precondition_unavailable`,
`concurrent_write` (after the retry budget), `io_failure`, `not_found`,
`validation_failed`, `permission_denied`, and the gate refusals.
`complete_task` and `update_task` can answer `content_unsafe` (a defective
frontmatter block) and `malformed_precondition` too. Every refusal writes
nothing, but the payloads differ: only the task-specific codes
(`refusals.TASK_CODES`) carry the explicit `nothing_written` marker; the
generic codes reused from `edit_note` (`not_found`, `validation_failed`,
`size_limit`, `io_failure`, and `content_unsafe` with its detail) keep their
existing payloads unchanged, and the precondition codes keep theirs. A
call that would change nothing answers `No changes for <path>`: nothing is
published, and there is no event and no refresh. A success states the new
line and id, a next occurrence's line, position and id, `content_hash`, the
timezone and resolved dates when a relative date or "today" was used, and
`index: refreshed` or `index: may lag (<code>)`.

Since #430 (`move_task`): `resume_unmatched` and `block_id_conflict` join
`refusals.TASK_CODES` (nothing written), and `task_move_incomplete` is a
**body** code rendered `disposition="partial"`, never with
`nothing_written` — the destination was published. Its sentinel carries four
optional fields that no other code may carry (a `Refusal` construction
check): `destination_path`, `source_id`, `destination_id` (absent for
`destination_changed`, `destination_not_a_task` and `destination_unverified`) and `reason`, one of
`concurrent_write`, `source_missing`, `source_changed`, `source_ambiguous`,
`destination_changed`, `destination_not_a_task`, `destination_unverified`, `vault_assignment_changed`,
`vault_anchor_lost_at_publish`, `vault_confirmation_unavailable`,
`permissions_not_applied`, `io_failure`. See "Moving a task (#430)".

### `list_tasks`: the new arguments, scope and cursor version 2

Every #350 argument keeps its name, position and default. The new ones are
optional: `due_from`, `scheduled_from`, `done_from`, `done_by`, `undated`,
`has_due`, `text`, `priority`, `recurring`, `exclude_tags`, `path`,
`order_by` (`due` | `priority` | `scheduled` | `done` | `path`), `detail`
(`full` | `brief`), `context` and `scope` (`default` | `all`).

- **Dates** accept `YYYY-MM-DD`, `today`, `tomorrow`, `yesterday`, `+Nd` and
  `-Nd` (N ≤ 3,660), resolved by `task_dates.resolve` in the caller's
  effective timezone against **one clock read per call**. Bounds are
  inclusive and exclude tasks without that date; `from > by` is
  `invalid_argument`. A configured zone missing from this build falls back to
  UTC, and the query line says `timezone: UTC (configured zone unavailable)`;
  never a refusal.
- **`text`** (1–256 characters, at most 8 terms) matches each NFC-casefolded
  term by `strpos` on `note_tasks.text_fold`, which is folded in Python at
  extraction. That is collation-independent, unlike `ILIKE` or `lower()`,
  whose folding depends on the database ctype. With it, the header counts
  `tasks with cut text` (L13).
- **Tags, amended** (supervisor ruling 5). An argument and every stored tag
  are normalised the same way (lower-cased, `/` runs collapsed, a trailing
  `/` stripped). `tags` is `tag_prefixes @> ARRAY[…]` and `exclude_tags`
  `NOT (tag_prefixes && ARRAY[…])`. Matching is by `/` segment and
  case-insensitive: `waiting-for` matches `#Waiting-For/x`, never
  `#waiting-forever`. The plugin's substring match (`#home` matches
  `#homework`) is rejected. Every row that matched under #350 still matches.
  A normalised value must match `[a-z][a-z0-9_/-]*`, so a value outside the
  tag grammar (`2024`, `a.b`, a non-ASCII tag), which under #350 returned an
  empty page, is now `invalid_argument`; the `tags:` echo is the normalised,
  lower-cased value. A path containing a backtick is now shown with the
  backtick escaped (as `\u0060`, see "Every printed path goes through one
  escaper"); #350 printed it raw.
  `tag_prefixes` is uncapped and lossless (at most 64 prefixes per tag and
  4,096 per task, by construction), so a filter can never disagree with the
  stored tags.
- **Scope.** `default` drops tasks whose note lies under an excluded folder,
  or whose note tags (a leading `#` stripped) match an excluded note tag by the
  same segment rule; `all` drops nothing. It applies to `path` and `folder`
  too. The query line always states the scope and `excluded by scope: N
  tasks`, so exclusion is never silent; with no settings saved, nothing
  changes. Since #434 `default` also applies the caller's task rule, and
  `all` lifts it too; `excluded by scope` still counts only the folder and
  note-tag exclusions (see "The task rule (#434)").
- **Rows.** `full` inserts ` — id <id>` after `path:line` (` — id pending` for
  a row whose `task_key` is still NULL). `brief` is one row of at most 260
  characters plus the escaped path, which is never cut because the write tools
  need it exactly. `context=true` appends each stored context line as
  `    ┆ <line>` (no context line can begin `- [`), plus
  `    ┆ (context cut)` when cut.
- **Header.** Line 1 is #350's, plus `task ids pending: N tasks`. Line 2, the
  query line (≤ 600 characters; the timezone and resolved dates are never
  cut), appears whenever a new argument is given, a relative date was
  resolved, or the scope excluded something.
- **Cursor version 2**: `{"v":2,"o","f","ob","k":[…],"p"|"h","l"}`, with the
  #350 owner discriminator, compact form, 2,048-character cap and checks. `f`
  digests every normalised filter **with its dates resolved**, the scope and
  the effective exclusion lists, so a settings change, or a relative-date
  query continued after midnight, refuses the cursor (L4). A version-1 cursor
  is refused `invalid_argument`, once, after the upgrade. `order_by="done"`
  runs newest first, with the resume predicate expanded for the mixed
  direction.
- **During the version-5 backfill** only `text` and `recurring` read new
  columns. On rows with a NULL `task_key` they fall back (`lower(text)`; the
  `🔁` signifier anywhere on the line), and the response carries an
  `Incomplete list: … approximate until the next index pass.` notice of at most
  120 characters. Every other filter reads version-4 columns and is exact.

**Bounds, as measured** (S4 audit; synthetic worst case: every count 10
digits, a 10-digit line, a 23-character id, a 1,024-character folder echo, 32
tags of 128 characters):

- With no query line, a row always renders, abbreviated if necessary, down to
  the 1,000-character minimum cap, and the response never exceeds the cap.
  `response_cap_too_small` is returned only when no abbreviated row fits at
  all, and an empty result is never refused.
- The text keeps 40 characters. In the extreme case at B = 1,000 the path
  share can fall to 9 characters, because the id token costs 29 (L22); 40 + 40
  needs 1,031.
- With the query line, a row always renders from 1,531 (guaranteed at 1,600);
  40 + 40 needs 1,608, or 1,641 with the incomplete-list notice.
- Header line 1 ≤ 480; the query line ≤ 600 (measured 591, the four free-text
  echoes shrinking from 32 to 24 characters when needed). The abbreviated
  row's fixed structure measured 86 characters, plus 29 for the id token and
  18 for `— context omitted`.

### `task_agenda`

`task_agenda(date="today", days=7, folder?, tags?, exclude_tags?,
scope="default")`, `days` 1–31. Every section is `state='open'`, owner- and
scope-scoped, and read from one `REPEATABLE READ, READ ONLY` snapshot. The
sections are disjoint by construction:

| Section | Predicate | Cap |
| --- | --- | --- |
| overdue | `due ≤ D−1` | 25 |
| due today | `due = D` | 25 |
| scheduled and now due, no due date | `scheduled ≤ D ∧ due IS NULL` | 15 |
| scheduled and now due, due later | `scheduled ≤ D ∧ due ≥ D+days+1` | 15 |
| upcoming, grouped by date | `D+1 ≤ due ≤ D+days` | 50 |

Every open task due on or before `D+days`, or scheduled on or before `D`, is
in exactly one. Rows are brief, and every section header states its total. A
capped section ends with the exact `list_tasks` arguments that continue it
(dates resolved, `has_due=false` where needed, which is why `has_due` exists)
and a cursor minted **only from a row actually shown**; a section that showed
no row gives the arguments without a cursor, which continue from its first row
(Codex spec review r1 #5). Below a 2,800-character response cap it refuses
`response_cap_too_small` (3,121 while it carries the #434 rule line).
Class `scan`, annotations `_READ_ONLY`.

### The task rule (#434)

**A checkbox is not a task, and the server must not pretend it is.** #428
treated every markdown checkbox as a task. Checkboxes are also checklists,
runbooks, verification steps, acceptance criteria, packing lists, meeting
agendas and the step lists inside work tickets, and a vault that AI agents
write into collects them fast: agents produce checkbox lists freely (plans,
procedures, "done when" criteria, status notes), and none of those is a
commitment anyone must act on. Listing every unchecked box as an open task
breaks the three things an agent uses the task tools for: "what is on my
plate" answers are dominated by non-tasks, a `text` search matches procedure
steps, and `add_task`'s duplicate refusal and similar-task list fire on
checklist lines. The evidence that drove the change, from one real vault:
1,868 open checkboxes, 314 tasks, 1,554 (83%) not tasks; in that vault's
dedicated task lists every open checkbox carried a date, a priority, a
recurrence rule or a workflow tag. The two populations shared folders and
notes, so #428's default scope (excluded folders and note tags) could not
separate them. The Tasks plugin's answer is its global filter, which #428
deliberately left unmodelled (#428 L12). **#434 reverses L12 for the global
filter**: it is rule `filter`. "Remove scheduled date on recurrence" stays
unmodelled.

**Three rules, per owner scope.** The effective rule is one of:

- **`all`** — every checkbox is a task. **The default, and it must stay the
  default**: plain checkboxes keep working for a vault whose checkboxes are
  its tasks, it is what the plugin does with no global filter, and an
  existing deployment sees no change until someone opts in (owner decision
  Q5).
- **`fields`** — the row has a non-NULL `due`, `scheduled`, `start`,
  `done_on`, `priority`, `recurrence`, `created` or `cancelled`, or matches
  one of the scope's task tags. Task tags match exactly as
  `list_tasks(tags=…)` does: by `/` segment and case-insensitively, through
  `tag_prefixes` (`tags_any` is `NOT tags_none_clause`, the existing NULL-safe
  clause), so `waiting-for` matches `#Waiting-For/bob` and never
  `#waiting-forever`. Zero task tags is valid and means "fields only".
- **`filter`** — `strpos(text, F) > 0`: a case-sensitive substring of the
  stored `text` (the line after the checkbox, right-stripped, cut at 1,000
  characters), the plugin's own `description.includes(globalFilter)`. No
  folding: `#Task` does not satisfy `#task`; `#tasks` does, and so does a
  filter inside inline code or inside a field value, because the plugin
  tests the whole body too.

**Query time, one place, never stored in the index.** The rule is a
predicate over indexed columns evaluated per call, so changing it needs no
re-index. `task_rule.rule_clause(eff)` is the rule as SQL (`None` under
`all`); `task_query.scope_clause` keeps its name and meaning ("the default
scope's keep predicate") and is now `location_clause ∧ rule_clause`. Its
callers — the `list_tasks` page and counts, the `task_agenda` totals and
rows, and `task_write.duplicate_scan` (exact and similar) — get the rule
with no code of their own. A test pins that `duplicate_scan` and
`_Filters.scope` call `scope_clause` and that nothing else imports
`rule_clause`. Do not add a second evaluation of the rule anywhere: the
listing, its counts, the agenda and the duplicate scan must never disagree
about what is a task. `scope="all"` lifts the rule together with the
location exclusions. The rule is a further `AND` inside the same statements,
so the owner predicate and tenancy are untouched. `task_rule.extracted_is_task`
is the Python twin over an `ExtractedTask`, used only for the write tools'
statement; an integration test asserts the two agree on every version-5 row.

**Uncertain rows are kept and counted, not excluded** (D3, owner decision
Q2). Under `filter`, a row with `text_cut` whose stored 1,000 characters lack
F may carry F after the cut. Under `fields` with task tags, a row with
`tags_cut` (a 65th tag, or one over 128 characters, was dropped) and no field
and no task-tag match may carry a task tag that was dropped. Both are listed
and counted as `kept though unsure`. Excluding them would hide a real task
behind a count; keeping a rare non-task is visible and harmless. Fail
visible.

**Rows awaiting the version-5 backfill** (NULL `task_key`). `filter` reads
only version-4 columns and is exact. `fields` is exact for the dates,
priority and tags, and judges the NULL `recurrence` / `created` /
`cancelled` by the presence of `🔁`, `➕` or `❌` in the stored text,
which is approximate; under `fields` the `task ids pending` count ignores the
rule (it stays the conservative "might match" count), and while it is
non-zero the rule line says `rule approximate for <P> tasks until the next
index pass`.

**Counts and the rule line.** With *other* = every filter of the call except
the default scope, L the location predicate and R the rule: `excluded by
scope` = other ∧ ¬L (the rule is not consulted, so this count is unchanged
from #428); `excluded by rule` = other ∧ L ∧ ¬R; `kept though unsure` = other
∧ L ∧ R ∧ unsure. The rows of `scope="all"` are exactly the default rows plus
the two excluded sets, all disjoint; an integration test pins the identity
for each rule with folder and note-tag exclusions configured. A default-scope
response carries the rule line (after the query line in `list_tasks`, which
is then always present; after the header in `task_agenda`) **iff** the rule
is `fields` or `filter`, or a configured rule could not be applied:

```
Rule — task rule: fields — task tags: <n>[ [<name>, … +K more]] — excluded by rule: <N> tasks — kept though unsure (tags cut): <U> tasks[ — rule approximate for <P> tasks until the next index pass] — pass scope="all" to list every checkbox
Rule — task rule: filter <json F> — excluded by rule: <N> tasks — kept though unsure (text cut): <U> tasks — pass scope="all" to list every checkbox
Rule — task rule: all (the configured rule cannot be applied: <reason>) — pass scope="all" to list every checkbox
```

Every count is stated even at 0. F is one JSON string literal
(`task_rule.quote`, which also escapes U+0085, U+2028 and U+2029), so it
cannot forge a token or a row. `RULE_LINE_MAX` is 320; every part except the
task-tag names is mandatory and never cut (measured worst cases 235 for
`fields`, names filling the rest, and 284 for `filter`). The response-cap
guarantees rise by at most 321: a `list_tasks` row always renders and nothing
is refused from 1,921 characters (`LIST_WITH_RULE_MIN_BUDGET`; measured
1,878), 40 + 40 characters of path and text with the incomplete notice from
1,962 (`LIST_WITH_RULE_FULL_BUDGET`; measured 1,955), and `task_agenda` is
refused below 3,121 (`AGENDA_WITH_RULE_MIN_BUDGET`). Pinned by
`test_rule_line_min_budget` / `test_rule_line_full_budget`. Rule tokens on
the query line were rejected: it was measured at 591 of 600 characters, and
raising its bound would change every query-line response, ruled or not.

**Byte-identical under `all`.** Under a chosen or inherited `all`, and under
`scope="all"` with any rule, no predicate is built, no line is added, and the
cursor digest (`filters_digest`) carries no `"rule"` key, so every response
and every outstanding cursor is byte-identical to v1.3.0. This is the 1.0
tool-contract promise (only response text and descriptions are added to; no
argument, schema, annotation or refusal code changed), pinned by the existing
golden and render tests, an integration test running a fixed call set under
an absent row and under `task_rule='all'` with tags and filter filled in, and
a pre-change cursor accepted after it. Under `fields` the digest carries
`{"kind":"fields","tags":[…]}`, under `filter` `{"kind":"filter","filter":F}`,
so a cursor is refused after a change of kind, of task tags under `fields` or
of the filter text under `filter`, and survives a change of the unused value.

**A rule the server cannot apply is `all`, and says so** (D8). The CHECKs and
the validators make it unreachable through this server, but if
`task_settings._merge` meets an unknown kind, `filter` with NULL or blank
text, or a stored filter text the validator refuses, it does not build a
predicate from it: the effective rule becomes `all` with a reason (`unknown
rule`, `filter rule without filter text`, `filter text not allowed`), one
WARNING per call names the owner id (never the text), and the rule line
reads as above. A NULL in a substring predicate would otherwise drop rows
uncounted. The write tools and the cursor digest treat it as `all`.

**Storage and inheritance.** `task_settings.task_rule` (NULL: the server's
rule), `task_tags` (`NOT NULL DEFAULT '{}'`, ≤ 32, lower-case, no `#`) and
`global_filter` (NULL: none); migration 040 (see
[schema and migrations](schema-and-migrations.md)). **The rule is inherited
as one unit**: a NULL `task_rule` takes `TASKS_RULE`, `TASKS_RULE_TAGS` and
`TASKS_GLOBAL_FILTER` together, a set one takes the row's kind, tags and
filter (owner decision Q4). Per-field inheritance was rejected: a list column
would need a fourth state, and a user choosing `filter` could silently
inherit a filter text the card never shows. `effective()` is one indexed
read per call with no cache, so a saved change applies on the next call.

**The filter text is validated because `add_task` writes it into notes.**
One function, `task_rule.normalise_filter`, checks `TASKS_GLOBAL_FILTER` at
startup and the card at save: spaces and tabs stripped at both ends; 1–64
characters; not whitespace only; one line (no control character, line break,
U+0085, U+2028 or U+2029); no backtick (it would open inline code and change
how the added line is masked); no Tasks field signifier and no U+FE0F (it
would add a field to every line it is prepended to); no `%%`, `<!--` or
`-->` at all, balanced or not (a filter is a marker, never a comment); and
the caller-text structure rules of `task_rule.structure_problem` with
`context=True`, which `task_write._structure_refusal` shares, so F may not
begin with a list marker, a checkbox (`[` + one character + `]`), a heading
marker or `>`, nor hold a run of three backticks or tildes. `#task`, `TODO`
and `[task]` pass. Allowing any string, as the plugin does, was rejected:
the plugin never prepends to a line that its own reader re-reads with
masking. Task tags pass the card's tag grammar.

**`add_task` prepends the filter, and checks the result again** (D7, owner
decision Q3). Under `filter`, when the serialised line's body does not
contain F (case-sensitively), the description becomes `F + " " + text` and
the line is serialised again: the plugin's own `GlobalFilter.prependTo`.
Prepending, not appending before the field run, because it is what the plugin
does, it cannot touch the trailing field run (a non-tag filter such as
`TODO` or `[task]` needs no special case), and it keeps F inside the first
1,000 characters of a line the server prepended it to. (One server-written
line can still be an unsure row: a description near 1,000 characters whose
caller supplied F as one of the call's tags — nothing is prepended, the tag
sits past the stored cut, and the row is kept and counted as unsure.) A
combination over 1,000 characters is refused `invalid_argument` naming the
global filter. **The structure check runs again on the combined
description** before any dry-run answer and before publication, so a filter
text that reached the row some other way (a manual edit, a future writer)
still cannot open a comment or a fence that hides the rest of the note.
Before prepending, the planner also runs the settings' own filter validator
on F — every rule, not only the structure rules — and refuses with nothing
written if it fails, so the guarantee does not rest on the settings layer.
Verification uses the final line; the response and dry run say
`global filter added: <json F>`.

**Under `filter`, a duplicate is matched in either placement of F** (found
by the independent verification of #434). Tags usually sit at the END of a
line, while the server prepends F, so comparing only the final line's
description key would let `add_task(text="Renew passport")` add a second
copy next to an existing `Renew passport #task`. The exact-duplicate check
therefore compares a small set of candidate keys, each built with the same
`normalise_description` / `description_key` the extractor uses: the final
description (F in front), the caller's description with F as a trailing
token, and — for the check against the target note's own bytes only, which
is rule-independent — the caller's bare description. F is not a similar-task
term on either side. A filter in the middle of an existing description is
not matched (accepted limitation).

**The rule never blocks a write, and every write states a non-task.**
Resolution reads the note's bytes and never consults `note_tasks` scope, so
an id from a `scope="all"` listing works under any rule. `add_task` under
`fields` writes a line with no field or task tag as asked; when
`extracted_is_task` over the written line's own extraction says it is not a
task, `add_task` and `update_task` (result and dry run) carry
`note: not a task under your task rule "<kind>" (…), so default listings
will not show it; list_tasks(scope="all") will.` `update_task` never re-adds
F (L8). `complete_task` is unchanged. The statement never changes the
outcome classification or the usage row.

**The duplicate check is split on purpose** (owner decision Q1). The index
side and the similar list follow the rule, so a checklist line elsewhere no
longer refuses or crowds a new task. The target note's own byte check stays
rule-independent, as it is scope-independent: the same words in the same note
are almost always the same intent (`update_task` can date that line;
`allow_duplicate=true` overrides).

**Accepted limitations** (the `task-rule` change's L1–L11):

- **L1** The rule reads indexed columns only: an invalid date (stored NULL)
  and the unindexed `🆔`, `⛔` and `🏁` do not make a line a task under
  `fields`.
- **L2** Dates and priority are read anywhere on the line (#428 L2), so a
  checklist line quoting `📅 2026-01-01` counts under `fields`.
- **L3** `filter` is a case-sensitive substring test of the whole body, as
  the plugin's is; it also counts text inside a field value or inline code,
  and `#task` matches `#tasks`.
- **L4** Rows whose verdict depended on cut text or cut tags are listed and
  counted; they may be non-tasks.
- **L5** During a version-5 backfill, `fields` approximates recurrence,
  created and cancelled by signifier presence; the rule line says so.
- **L6** Rolling back to v1.3.0 needs `alembic downgrade 039` first, which
  drops every saved rule; the old image then lists every checkbox without a
  statement.
- **L7** The note line is decided from the written bytes; the listing
  reflects them after the write-time refresh, or the next pass if it lagged.
- **L8** `update_task` never re-adds the global filter; a description
  replacement that drops a non-tag filter makes the line a non-task, and the
  response says so.
- **L9** The duplicate check against the target note's own bytes ignores the
  rule.
- **L10** The plugin removes a global-filter tag from a task's tags when it
  reads the line ("remove global filter from description" is not applied
  either); this server keeps it in `tags` and `tag_prefixes`, so with F =
  `#task` `list_tasks(tags=["task"])` matches every filter-rule task.
- **L11** A `scope="all"` response does not mention the caller's rule; its
  query line says `scope: all`.

### Moving a task (#430)

`move_task(path, id, to_path, to_section=None, allow_duplicate=False,
resume=False, dry_run=False, expected_hash=None, to_expected_hash=None)` moves
one task line with its whole uncapped continuation block from one note to
another, or to another place (`to_section`) in the same note. A move is a
two-note write; the bar, from the issue, is **a duplicate is acceptable, a
loss is not**. The record is the `task-move` change under `openspec/`
(design D1–D19, the D10 outcome table, the D11 partial outcome). The pure
half is `task_write.plan_move`, `plan_move_within`, `plan_relocated_removal`,
`destination_still_holds`, `verify_move_insert` and `verify_removal`; the
wiring is `move_task_impl` / `_move_between` in `src/mcp_server/tools.py`.

**This is the smaller first version (owner decision Q0).** The moved task is
a top-level, unquoted task (indentation width 0, no blockquote prefix), and
its block may hold only plain indented lines, blank lines and indented
sub-tasks. A nested task, a callout task, a block holding a blockquote line
(after its indentation, `>`), a fence line (after its indentation, three or
more backticks or tildes, whether the fence closes inside the block or not)
or a heading line, and a destination region whose last top-level task is
quoted are all refused `task_malformed`, nothing written in either note, the
refusal naming the line and pointing at `edit_note`. So the moved lines'
contents arrive **byte for byte**: no prefix is added or removed, every list
marker is kept (an ordered `3.` stays `3.`, nothing is renumbered), and no
field, tag, status, rule text, block link or trailing whitespace changes. The
heading refusal matches the masked line *after its indentation*: the vault's
heading scan recognises only unindented `#`, and every line of a block is
indented, so the plain scan could never fire there (`  # Notes` under a task
is a heading inside the list item in Obsidian). The wider design — nested and
callout tasks through prefix re-framing — is kept at the end of the change's
`design.md` as the documented next step, not built.

**Resolution and the block.** Exactly `complete_task`'s resolution from the
source's bytes read through its anchored descriptor (#428 D2): any checkbox
of any status, whatever the task rule; a suffixed id needs `expected_hash`
in every mode. The block is `continuation_block`'s, uncapped (the index's
8-line / 600-character context cap never applies to a write). A task moves
with its subtree; the line alone is never moved, because its children would
silently change owner. Every moved task keeps its key (its text is
unchanged); `.<i>of<n>` suffixes renumber in document order in either note,
and the response says so.

**Placement and terminators.** `add_task`'s placement on the destination (on
the note with the block removed, for the same note): after the full block of
the region's last top-level task (never a task of the moved block), else
after the region's last non-blank line, else after the heading or at body
start. Unlike `add_task`, the moved task keeps its own marker and gets no
prefix. Every moved line takes the destination's terminator `T` (the line it
follows, else the note's first terminator, else LF), so a CRLF note never
receives LF lines (Q8). Exactly two pre-existing terminators can change: an
insertion at the end of a destination without a final terminator gives the
old last line `T` and leaves the last moved line unterminated; a removal of a
block that ends a source without a final terminator takes the terminator of
the line before it (D7), so both files keep their final-terminator state.

**Verification.** A removal is the one span kind `verify` refuses, so the move
has its own verifiers and the #428 planners and `verify` are unchanged.
`verify_move_insert` re-derives from the two texts: exactly one whole-line
insertion with the moved contents and `T`; every pre-existing line, task,
owner, code mask and heading unchanged; the frontmatter unchanged; every moved
task re-extracting with the same text, key, status, dates, priority, tags,
recurrence and cuts as at the source, owned as in the block, with its source
code mask. `verify_removal` checks the D7 span, the remaining lines and their
terminators (but for the end-of-file case), the task set losing exactly the
moved tasks, owners, masks, headings and frontmatter. A same-note plan is
verified as that removal followed by that insertion on the intermediate text.
A `^block` id carried by a moved line that already ends a destination line
(case-insensitive) is refused `block_id_conflict` (Q6); a moved block id is
named in the response, with the warning that links to it in the source no
longer resolve (L4).

**Duplicates and `resume` (Q4, Q5).** Decided from the destination's current
bytes, never the index. A destination task with the moved key, whatever its
block, or (for an open moved task) an open task with the same normalised
description, is `duplicate_task` unless `allow_duplicate=true`; when the match
is byte-identical, the refusal names both `allow_duplicate=true` and
`resume=true`. **An identical block is never taken as proof of an earlier
move**: two notes can hold independent identical tasks. `resume=true` means
only "the destination already holds this exact block; insert nothing and
remove the source copy", and needs exactly one byte-identical copy
(`resume_unmatched` otherwise); it cannot be combined with `allow_duplicate`,
`to_section` or a same-note move.

**Publication order (D10): destination first, and the source written only
after a re-check in the same synchronous step.** Phase 1 reads both notes,
runs both precondition ladders (`expected_hash` binds the source, a bare id
satisfies required mode there; `to_expected_hash` binds the destination,
which is exempt like `add_task`), plans and verifies both off the loop, and
publishes the destination with `write_file_at(…, expected=)`; an in-call
conflict without `to_expected_hash` repeats from reading both notes, at most
3 attempts. The destination is refreshed, then its `modified` event recorded.
Phase 2 publishes the source removal through **one** confirmed publication
whose synchronous callback first re-reads the destination through its
anchored target and requires the moved lines at their position
(`destination_still_holds_task`: the bytes at their position and, under the
pass's own extraction with code masking, still the moved task, its sub-tasks,
its block and its code masks) — with no `await` between that check and the
source write. *Holds* lets the write run; *changed* (the lines absent or
different, or no file) stops with `destination_changed`; the bytes in place but
no longer read as the task (an unclosed fence above them) stops with
`destination_not_a_task`, completed by repairing the note and `resume=true`
(or, after reading the source, removing the destination copy by hand); *unverified* (the read
itself failed, or the bytes are not valid UTF-8) stops with `destination_unverified`, which claims nothing about
the contents. An in-call conflict at the source without `expected_hash`
re-reads the source and re-plans the removal only when the moved key
resolves to exactly one task whose block is byte-identical to what was moved
(`plan_relocated_removal`), else stops `source_missing`, `source_changed` or
`source_ambiguous`. A destination refresh that reports `superseded` can never
be followed by a source write unless the later check passes. Rejected: source
first (a failure between leaves a loss), one atomic two-file publication (no
primitive), a journal, rolling back the destination (itself a racing,
byte-removing publication), and automatic convergence on an identical copy
(Codex spec r1 #2).

**File permissions (#447).** Both publications replace an existing regular
file, so each applies the edit rule to its own note (bits, access ACL, group,
with #447's group translation and mode-only behaviour), never the create
rule. A P1/P2 or staged-bytes difference is that note's in-call conflict
(row 4 at the destination, rows 9–12 at the source). `PermissionsNotApplied`,
told apart from other `OSError`s by type, is a nothing-written `io_failure`
at the destination (row 6a) and the partial reason `permissions_not_applied`
at the source (row 14a, not retried, completed by `resume=true`).

**Partial outcomes (D11).** Every stop after the destination publication is
`task_move_incomplete`: `disposition="partial"`, never `nothing_written`, its
prose a fixed shape — `destination:` and `source:` lines stating only what
this call verified (it never says the source holds the task unless a re-read
found it there; a source it did not write is "this call did not change it";
a destination line says when it was re-checked; review r4), a `complete with:` line naming the exact call that finishes
the move (string arguments as ASCII-only JSON), the destination's
`content_hash` and `index (destination): …`. Every completing call omits
`to_expected_hash` or passes a fresh one, and the line says so when the call
supplied one. No completing call repeats the original `expected_hash` (a
concurrent source edit makes it stale); one helper (`_completing_call`)
renders every call: none for a bare id, the source's fresh `content_hash`
for a suffixed id, and, for an id taken from a listing, an instruction to
add it if the id carries a suffix. An OS
error from the destination publication other than
`PermissionsNotApplied` is `publication_uncertain` (partial) naming both
completing calls. A plain retry of a partial move is refused `duplicate_task`
and writes nothing; only `allow_duplicate` adds a copy and only `resume`
removes the source copy.

**Same note (D13).** Detected after both `open_mutable`s by `rel` equality;
two different `rel` paths to one inode (a hard link) are refused
`invalid_argument`. A same-note move is the ordinary single-note envelope
(`_run_task_write`) around `plan_move_within`: one read, one ladder
(`to_expected_hash` absent or equal to `expected_hash`), one plan of
non-overlapping spans over the original text, one publication, one refresh,
one event; a task already last among the region's top-level tasks (whatever blank or paragraph lines precede it) is left in place, and that or any unchanged result answers `No changes`. No duplicate check
against the moved block itself, no block-id check, no partial outcome.

**Refresh, events, usage, rate.** Each published note is refreshed after its
publication and before its event, in the task tools' order (not the generic
writers'), with no `may_hold_tasks` gate: `index (destination): …` and
`index (source): …` (`unchanged` for a `resume`, which publishes no
destination bytes). A destination refresh that does not report `refreshed`
does not stop the source removal (Q10). Each refresh is its own transaction
holding at most one `notes_metadata` row lock, ended before the next begins,
so two opposite moves cannot deadlock. One write-bucket token per call (Q7),
one `write` concurrency slot held through both publications
(`CLASS_MAPPING_VERSION` 7). The usage row logs `path`, `id`, `to_path`,
`to_section`, `dry_run`, `allow_duplicate`, `resume` and the presence of each
hash, plus `move_outcome`, `task_refresh` (source), `task_refresh_to`
(destination) and `task_write_attempts` as `<phase 1>/<phase 2>`; never task
text. The task rule never blocks or alters a move; the response states its
verdict (`task_rule.not_task_note`) like the other task writes, and says when
the destination is in a folder the default scope excludes and the source is
not.

**Accepted limitations** (the change's L1–L20, in short):

- **L1** The shared publish path's residual window (#431) is inherited, once
  per note.
- **L2** A process killed between the two publications leaves the task in
  both notes and returns nothing; the agent completes with `resume=true`.
- **L3** `resume=true` trusts the caller that the identical copy is the one
  an earlier move wrote.
- **L4** Links and block references to the moved lines are not rewritten.
- **L5** Only the two end-of-file terminators described above change.
- **L6** Nested and callout tasks, blocks with a quote, fence or heading line,
  and a quoted destination anchor are refused in this version.
- **L8** The default-scope note covers excluded folders, not excluded note
  tags.
- **L9** Ordered markers are kept as written; nothing is renumbered.
- **L10** Suffixed ids sharing a moved key renumber in both notes.
- **L11** A block holding a heading is refused.
- **L12** A partial outcome, or concurrent moves of one task to different
  destinations, can leave it in two notes (N concurrent moves: N, or N + 1
  when every source removal stops partial); never in none.
- **L13** When the destination refresh lags and the source's succeeds,
  `list_tasks` shows the task in neither note until the next pass.
- **L14** The change feed shows two `modified` events, not a task-level move.
- **L15** Two paths to one inode are refused.
- **L16** Verification proves task identity, ownership, code status and
  headings, not identical Markdown rendering.
- **L17** **The one window that can still lose the task**: an outside writer
  replacing the destination with a version lacking the moved lines after the
  presence check and before the source rename (or at any time after the
  move) leaves the task in neither note while the move reports success. It is
  the #431 residual across two files; the moved lines are in the response.
  #447's captures sit between the check and the rename, so the window is
  longer by those steps.
- **L18** A harmless edit above the inserted lines fails the presence check:
  a stop and a duplicate, never a loss.
- **L19** A move into an excluded sync-conflict copy (#443) completes with
  `index (destination): may lag (not_indexed)`; no exclusion notice is
  printed.
- **L20** A permission-only change to either note during the call is an
  in-call conflict.
- **L21** The source write's own compare-to-rename window (#431): an outside
  save of the source between the byte comparison and the rename is
  overwritten, as with `edit_note`; inherited, not introduced.

### Metadata and visibility

The four #428 tools are registered after `hybrid_search`, in the order
`task_agenda`, `complete_task`, `update_task`, `add_task`, so the first 28
entries keep their order; `move_task` (#430) is appended after `add_task`, so
the first 32 keep theirs. The counts: 33 tools; 19 read-only (`task_agenda`
added by #428); 13 names in `WRITE_REQUIRED_TOOLS`; 12 in the write bucket; a
read-only grant lists 20; `CLASS_MAPPING_VERSION` 7. `complete_task`,
`update_task` and `move_task` are `_DESTRUCTIVE`, `add_task` is `_ADDITIVE`,
and the destructive rule is `(W − {create_note, add_task}) ∪
{request_upload}`. Each description is at most 4,000 characters and leads
with its contract. `SERVER_INSTRUCTIONS` keeps its 512-character lead
byte-identical and names the six task tools in one sentence, within the
2,000-character cap.
