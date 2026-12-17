Refs #442.

## Why

Tool results are read by an agent, line by line. Most tools print vault paths into their result text as they are. The mutable-path validator (`_mutable_parts`, `src/services/vault.py:1614`) refuses NUL, `..` and unencodable names, but a line feed, carriage return or other control character is legal in a file name on the vault's filesystem. A sync client or an import can create one in the caller's own vault.

A file whose name holds a line break therefore makes a result span extra lines, and the text after the break is chosen by whoever named the file. It can look like any line a tool prints: a listing row, a notice, a `partial success` line, or text shaped like `MCP-REFUSAL {"code":…}`. #442 found this in `move_note` (`Moved {from_rel} → {to_rel}`, `src/mcp_server/tools.py:7118`). The inventory in `design.md` shows the read tools are the wider exposure: `list_files`, `list_notes`, `get_recent`, `find_orphans`, the graph tools and the `keyword_search` / `semantic_search` / `find_related` rows print **vault-enumerated** paths raw, so a file name alone can forge a row the agent then acts on, without the agent ever having typed the path.

Parts of the project already handle this. The task tools print paths through `_escape_task_path`. `hybrid_search`, `get_changes` and reranked rows use `change_feed.quote` (a JSON string literal). `read_file` and the `set_frontmatter` dry-run header use `json.dumps`. `read_note` returns structured fields. This change applies one rule to everything else.

Severity is low: the name must be in the caller's own vault, and usage classification never parses prose. The cost of leaving it is a silently misleading result, which is the failure this product treats as expensive.

## What Changes

- **One path renderer**, `render_path(p)`, in a new `src/services/rendered_path.py` so both the tool layer and the service-layer error messages can use it:
  - a path with no character in the trigger set `T`, and not starting with `"`, is returned **unchanged** (byte-identical to today);
  - any other path is rendered as one JSON string literal, quotes included, with `T` escaped as `\uXXXX` (or `\n`, `\r`, `\t`, `\b`, `\f`), plus `"` and `\`.
  - `T` = U+0000–U+001F, U+007F–U+009F, U+2028, U+2029 and the lone surrogates U+D800–U+DFFF. That is every Unicode line terminator, every C0/C1 control and DEL.
  - The rendering is injective: a raw rendering never starts with `"`, a quoted one always does and decodes with `json.loads` to the exact path.
- **One line-safe renderer**, `render_line_safe(s)`, for the note-controlled text printed in the same row as a path (title, tags, link excerpt): each character in `T` becomes its escape and nothing else changes. It is not injective, by design (these fields are not handles a caller passes back). A filename-stem title holds the same bytes as the path, so escaping the path alone would leave the row forgeable.
- **Every raw render in the inventory goes through them**: the write tools' success and partial-success lines (`create_note`, `edit_note`, `move_note`, `delete_note`, `set_frontmatter`, `write_file`, `delete_file`, `import_from_url`, `request_upload`, `request_download`, `check_upload`); the read tools' rows and headers (`list_notes`, `list_files`, `get_recent`, `find_orphans`, `get_backlinks`, `get_links`, `get_neighborhood`, `find_related`, `keyword_search`, `semantic_search`, `read_note`'s truncation notice); and the refusal prose that names a path, including the messages composed in `src/services/vault.py`, `vault_fs.py` and `transfer.py`.
- **Renders that are already safe keep their form**: `_escape_task_path` (task tools, pinned by #428), `change_feed.quote` (`hybrid_search`, `get_changes`, `rerank=true` rows), `_header_scalar`, `json.dumps` headers, `_move_arg`, and `read_note`'s structured `path` field.
- No new setting, no migration, no new refusal code, no change to a tool schema or description.

## Non-goals

- Refusing control characters in names at write time. Files already exist with them, a sync client can create more, and a refusal would make them unmovable through the server. Rendering is the fix.
- Bidi and invisible format characters (U+200E/F, U+202A–U+202E, U+2066–U+2069, zero-width). They do not break a line; the agent reads code points. Accepted limitation L1.
- Other Unicode whitespace (NBSP, U+3000, U+202F): not line breaks, and escaping them would change output for ordinary CJK names (L2).
- Changing `_escape_task_path` or the task tools' output.
- Caller-supplied query text echoed in headers (`keyword_search`'s `'{query}'`): not a path; the caller wrote it (L4).
- Log lines and security events: they have their own field allow-list (`security-event-logging`).

## Capabilities

### New Capabilities

- `rendered-paths`: how a tool's result text prints a vault path and the note-controlled text beside it — the trigger set, the two forms, injectivity, byte-identity for ordinary paths, the scope, and the renders that keep their own form.

### Modified Capabilities

None. The new capability states the rule once for every tool instead of restating it in `vault-write`, `file-access`, `file-transfer`, `note-read`, `wikilink-graph` and `search-quality`.

## Impact

- **Code:** new `src/services/rendered_path.py`; call sites in `src/mcp_server/tools.py` (about 150 interpolations, mechanical) and about 34 exception messages in `src/services/vault.py`, `vault_fs.py`, `transfer.py`.
- **Tests:** unit tests for both renderers (property: injective and `json.loads`-decodable; byte-identity over every path in the existing fixtures); a tool matrix that creates files named with `\n`, `\r`, U+2028 and U+0085 and asserts no forged line in any result; all existing goldens and fixtures unchanged.
- **Behaviour:** output changes only for paths holding a character in `T` or starting with `"`, and for titles, tags and excerpts holding a character in `T`.
- **Docs:** `docs/architecture/vault-tools.md` (a "Rendering paths" section), README release note.
