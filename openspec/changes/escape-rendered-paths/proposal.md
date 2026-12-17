Refs #442.

## Why

Tool results are read by an agent, line by line. Most tools print vault paths into their result text as they are. The mutable-path validator (`_mutable_parts`, `src/services/vault.py:1614`) refuses NUL, `..` and unencodable names. A line feed, carriage return or other control character is still legal in a file name on the vault's filesystem, and a sync client or an import can create one in the caller's own vault.

A file whose name holds a line break therefore makes a result span extra lines, and whoever named the file chooses the text after the break. It can look like any line a tool prints: a listing row, a notice, a `partial success` line, or text shaped like `MCP-REFUSAL {"code":…}`. #442 found this in `move_note` (`Moved {from_rel} → {to_rel}`, `src/mcp_server/tools.py:7118`).

The inventory in `design.md` shows the exposure is wider than the write tools. Most of the extra sites print a path the server read itself, not one the caller typed:

- the read tools' rows (`list_files`, `list_notes`, `get_recent`, `find_orphans`, the graph tools, `keyword_search`, `semantic_search`, `find_related`);
- `move_note`'s preflight refusals, which name backlink sources and stale index rows;
- `check_upload`, which prints a stored path;
- symlink refusals naming a resolved target;
- every message that prints a mutable target's `rel`. That is the **canonical** path, resolved through any symlinked parent (`vault.py:1718–1747`), so it can contain names the caller never typed;
- trash recovery messages naming a generated destination.

Two serializers also emit raw line separators. The `MCP-REFUSAL` sentinel uses `json.dumps(..., ensure_ascii=False)` (`src/services/refusals.py:353`), which leaves U+0085, U+2028 and U+2029 unescaped. Its `path` and `destination_path` can hold a canonical path, so the forged text can end up after the sentinel, and the sentinel is then no longer the last line. FastMCP's text block for `read_note`'s structured result has the same defect, and the filename-derived `title` field appears in it.

Some renders already handle this: the task tools (`_escape_task_path`), `hybrid_search`, `get_changes` and reranked rows (`change_feed.quote`), `read_file`'s base64 header and `move_task`'s completion calls (`json.dumps`, ASCII). This change applies one rule to everything else.

Severity is low. The name must already be in the caller's own vault, and usage classification never parses prose. Leaving it means silently misleading results, which this product treats as an expensive failure.

## What Changes

- **One path renderer.** `render_path(p)` lives in a new `src/services/rendered_path.py`, usable by the tool layer and by `src/services/`. If a path has no character in the trigger set `T` and does not start with `"`, it is returned **unchanged**. Otherwise it is rendered as one JSON string literal, quotes included. `T` is every C0/C1 control, DEL, U+2028, U+2029 and the lone surrogates. That covers every line terminator `str.splitlines` knows.
- **The caller round-trip contract.**
  - The caller JSON-decodes a quoted path token exactly once and passes a raw token verbatim.
  - Tools keep accepting the original path. The server never decodes a path argument.
  - One sentence states this in the server instructions.
  - Continuation examples (`read_note(path=…, offset=…)`, `read_file(path=…)`) print a valid argument literal.
- **Line-safe note text.** `render_line_safe(s)` handles the title, tags and link excerpt printed in a row beside a path. It escapes `T` and nothing else.
- **Line-safe JSON text.** The `MCP-REFUSAL` sentinel and the text block of a structured result (`read_note`) escape U+007F–U+009F, U+2028, U+2029 and lone surrogates in their serialized JSON. Decoded values, field order and ordinary Unicode bytes are unchanged, and a refused result still ends in exactly one sentinel line.
- **Full scope, nothing deferred.** Every raw site in the inventory changes: success, partial-success and warning lines, listing rows and headers, refusal prose (including the caller's own echoed path), `edit_note`'s dry-run diff labels, and every exception message composed in `src/services/` that names a path, a resolved target, a trash destination or a nested exception carrying one. Caller echoes are not deferred. Proving each site's provenance would cost more than calling the renderer, and the canonical `rel` makes "the caller typed it" untrue for many of them.
- **Renders that are already safe keep their form**: `_escape_task_path`, `change_feed.quote`, `_header_scalar`, `json.dumps` with ASCII output, and the structured fields' decoded values.
- No new setting, no migration, no new refusal code, no tool schema or description change. The server instructions gain one sentence.

## Non-goals

- Refusing control characters in names at write time. Such files exist, a sync client can create more, and a refusal would make them unmovable through the server.
- Bidi and invisible format characters (L1), and Unicode spaces other than U+2028/U+2029 (L2).
- Changing `_escape_task_path` or the task tools' row format.
- Non-path text the caller wrote (search queries), and log lines and security events, which have their own allow-list.

## Capabilities

### New Capabilities

- `rendered-paths`: how a tool's result prints a vault path and the note-controlled text beside it. It covers the trigger set, the two forms, injectivity on the filesystem domain, the caller round-trip contract, continuation literals, line-safe JSON serialization of the sentinel and of structured results, byte-identity for ordinary values, the scope, and the renders that keep their own form.

### Modified Capabilities

None. The rule is stated once for every tool, as `file-permissions` did for #447.

## Impact

- **Code:**
  - `src/services/rendered_path.py` (new);
  - `src/services/refusals.py` (`sentinel_line`);
  - the structured-result serialization seam for `read_note` (`src/mcp_server/server.py`);
  - `SERVER_INSTRUCTIONS` (one sentence; 1,897 of 2,000 characters today);
  - about 160 interpolations in `src/mcp_server/tools.py`;
  - about 70 exception messages in `src/services/vault.py`, `vault_fs.py`, `transfer.py` and the task services.
- **Tests:**
  - renderer properties;
  - a site-by-site matrix that asserts the exact rendered token and its count at each site;
  - sentinel and structured-text tests;
  - a listing-to-read round trip with look-alike names;
  - all existing goldens and fixtures unchanged.
- **Behaviour:** output changes only where a rendered field holds a character in `T` (or, for a path, starts with `"`). Two narrow exceptions are listed in the design (D7).
- **Docs:** `docs/architecture/vault-tools.md` ("Rendering paths"), CLAUDE.md key decision, README release note.
