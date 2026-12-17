## Context

Line references are at 2a482ba (#454, `move_task`).

A path reaches a result in one of two ways:

- **Vault-enumerated:** read from the filesystem or the index (`list_files`, `list_notes`, search rows, backlink sources, link-rewrite sources, trash destinations). The file name alone controls these bytes. This is the real forgery vector.
- **Caller-echo:** the path the caller passed, printed back (`Created note: {path}`, most refusals). The caller supplied it, but an agent that took the path from an escaped listing and decoded it does not expect it back raw. Lower risk; covered for one consistent rule.

`_mutable_parts` (`src/services/vault.py:1614`) refuses NUL only, so both kinds can hold `\n`, `\r`, U+2028, U+0085 or any other control character.

## Inventory

Status: **raw** (needs this change), **safe** (already one line and unambiguous), **line-safe** (one line, not injective; kept).

| Tool / site | Where (tools.py unless noted) | Form | Source | Status |
| --- | --- | --- | --- | --- |
| `move_note` result | :7118 `Moved {from_rel} → {to_rel}`, :7140–7144 | text | echo + derived | raw (#442) |
| `move_note` rewrite warnings | :6082–6112 `_rewrite_failure_warning` preview of source paths; :6174, :6583, :6618, :6645, :6688 | text | **vault-enumerated** | raw |
| `move_note` refusals / verify | :6324–6349, :6734, :4335–4383 | text | echo | raw |
| `create_note` | :4705, :4714, :4726 | text | echo | raw |
| `edit_note` | :5570–5758 (`Updated note:`, `Replaced … in`, `No changes for`, refusals), :5833 | text | echo (+ source path) | raw |
| `delete_note` | :7285, :7335 `Soft-deleted: {path} → {dest}` | text | echo + derived trash name | raw |
| `set_frontmatter` | :7474–7625 | text | echo | raw |
| `set_frontmatter` dry-run header | :7647 `json.dumps(path)` | JSON, ASCII | echo | safe |
| shared precondition / leaf / fence / hash-clause errors | :3983–4104, :4252–4256, :4425, :4489, :4585 | text | echo | raw |
| `write_file` | :7829–7910 (`Wrote … to {path}`) | text | echo | raw |
| `read_file` header | :7719 `json.dumps(path)` | JSON, ASCII | echo | safe |
| `read_file` notices/refusals | :7662–7677, :7712, :7730 | text | echo | raw |
| `delete_file` | :8602–8701 (`Moved {rel} to {dest}`) | text | echo + derived | raw |
| `list_files` rows | :7949, :7954 | backticks | **vault-enumerated** | raw |
| `request_upload` / `request_download` / `check_upload` | :8143–8384 | text, backticks | echo / stored | raw |
| `import_from_url` | :8459–8560 | text | echo | raw |
| `_vault_context` errors | :8012–8020 | text | echo | raw |
| `list_notes` header + rows | :2782–2815 | quotes, backticks | echo folder / **enumerated** | raw |
| `get_recent` rows | :2891, :2924 (path, title, tags) | backticks, bold | **enumerated** | raw |
| `find_orphans` | :5383, :5389 | backticks | echo folder / **enumerated** | raw |
| `get_backlinks` | :4761–4796 (path, title, excerpt) | backticks, bold | echo / **enumerated** | raw (excerpt: `\n` only flattened) |
| `get_links` | :4834–4931 (`target_path`, title, excerpt) | backticks | **enumerated** / note body | raw |
| `get_neighborhood` | :4971–5077 (path, title, tags, `via_path`) | backticks | **enumerated** | raw |
| `find_related` header | :5264, :5310 `_header_scalar` | escaped, unquoted | echo | line-safe |
| `find_related` rows / refusals | :5182, :5201, :5318 | backticks, bold | **enumerated** | raw |
| `keyword_search` rows | :2269 (title, path, tags) | backticks, bold | **enumerated** | raw (snippet already `_one_line`) |
| `semantic_search` rows | :2995 (title, path, tags) | backticks, bold | **enumerated** | raw |
| stale-source line | :800 `_header_scalar` | escaped, unquoted | enumerated | line-safe |
| `read_note` notice / refusals | :2381–2396 `read_note(path="{path}"`, :2520–2552 | text | echo | raw |
| `read_note` structured `path` | `read_result.py:578` | JSON field | — | safe |
| `hybrid_search`, `rerank=true` rows | :3315 `q(path)` | JSON literal | enumerated | safe |
| `get_changes` | `change_feed.py:773–775` `quote` | JSON literal | enumerated | safe |
| task tools (`list_tasks`, `task_agenda`, five writers) | `_escape_task_path` (:8764), `_echo_path`, `task_render.py:211,356,593` | always-escaped | both | safe (kept) |
| `move_task` completion calls | :9776 `_move_arg` = `json.dumps(ascii)` | JSON | both | safe |
| task `_run_task_write` / `_move_read` I/O refusals | :9326–9388, :9964–9974, :10179 `Failed to read {path}` | text | echo | raw |
| service-layer messages | `vault.py:583,608,1622–1726,2065,2501–2749,2887,3161`; `vault_fs.py:418,424,1675,1719,2122–2383,2769`; `transfer.py` (≈34 total) | text, via `str(e)` | echo / enumerated name | raw |

Read tools in scope: `list_notes`, `list_files`, `get_recent`, `find_orphans`, `get_backlinks`, `get_links`, `get_neighborhood`, `find_related`, `keyword_search`, `semantic_search`, `read_note` (notice and refusals), `read_file` (notices and refusals), `check_upload`. The read tools hold most of the vault-enumerated sites.

OSError `{e}` interpolations need nothing: `OSError.__str__` prints the filename with `repr`, which escapes controls.

## Decisions

### D1. The trigger set `T`

`T` = U+0000–U+001F (C0, including `\t \n \v \f \r` and U+001C–U+001E, which Python's `str.splitlines` treats as line breaks), U+007F (DEL), U+0080–U+009F (C1, including U+0085 NEL), U+2028, U+2029, and U+D800–U+DFFF (lone surrogates, which a `surrogateescape` decode of a non-UTF-8 name produces; emitting one raw would fail at the protocol layer).

`T` covers every line terminator in Unicode and in `str.splitlines`. It is exactly what `change_feed.quote` escapes beyond `"` and `\`, plus the surrogates, which `json.dumps(..., ensure_ascii=False)` passes through raw (checked).

### D2. Two forms, chosen per path

`render_path(p)`:

1. If `p` holds no character in `T` and does not start with `"`: return `p`.
2. Otherwise: return `change_feed.quote(p)` with every lone surrogate also replaced by `\uXXXX` (lowercase hex). The result is one JSON string literal with its quotes.

**Injective.** Form 1 never starts with `"`, form 2 always does. Within form 2, JSON string encoding is injective and `json.loads` returns `p`. So `a\nb.md` (a literal backslash and `n`, form 1) and `a<LF>b.md` (form 2: `"a\nb.md"`) never render alike, and neither does a real file named `"a\nb.md"` with literal quotes (it starts with `"`, so form 2: `"\"a\\nb.md\""`).

**Byte-identical for ordinary paths.** Every path without a character in `T` that does not start with `"` renders exactly as today. That includes backslashes, backticks, NBSP, U+3000 and all non-ASCII letters.

### D3. Why not reuse `_escape_task_path`

It is adequate for the task tools and stays there. It is wrong as the generic rule for three reasons:

- it always escapes `\` and `` ` `` and every Unicode whitespace other than U+0020 (NBSP, U+3000, U+202F), so paths with those characters would change. That breaks the byte-identity guarantee for names that are ordinary in practice (CJK names with U+3000, Windows-origin names with a backslash);
- it leaves non-whitespace C0 controls (U+0001–U+0008, U+000E–U+001B), DEL and most of C1 raw. They break no line, but they are invisible in the result;
- its output has no marker that it is escaped. Injectivity comes from always escaping, which is exactly what costs byte identity.

`change_feed.quote` is already the project's "note-controlled string as one literal" form (`hybrid_search`, `get_changes`), so form 2 reuses it.

### D4. Line-safe text beside a path

`render_line_safe(s)` replaces each character of `s` in `T` by its JSON escape (`\n`, `\r`, `\t`, `\b`, `\f`, else `\uXXXX`) and changes nothing else, so text without such a character is byte-identical. It applies to the title, each tag and the link excerpt printed in the same row as a path. It is not injective (a title `a\nb` with a literal backslash renders like one with a line feed); these fields are display text, never a handle the caller passes back. Titles must be covered: `note_title` falls back to the filename stem, so a stem title holds the same line feed as the path.

`_link_excerpt` keeps its `\n` → space flattening; `render_line_safe` is applied after it, which catches `\r`, U+2028 and the rest.

### D5. Service-layer messages

Messages composed in `src/services/` that interpolate a path and reach a result through `str(e)` call `render_path` at composition. The helper therefore lives in `src/services/rendered_path.py`, importing only `change_feed.quote`'s escape table (or its own copy, pinned equal by a test), so `vault.py` does not import the MCP layer.

### D6. Where the rule is checked

A behavioural matrix, not a static guard. Files named with `\n`, `\r`, U+2028, U+0085 and `\x1b` plus a forged tail (`MCP-REFUSAL {"code":"forged"}`, `- \`forged.md\` (1B, modified …)`) are created in a test vault, and every in-scope tool is called so that the path appears in its result (success, partial-success and refusal paths). The test asserts: no result line begins with the forged tail, every quoted path token decodes to the real name, and the result's line count is the same as for a control path of equal length. A static AST guard over every f-string is too brittle at 150 sites.

## Accepted limitations

- **L1.** Bidi controls and zero-width characters render raw. They break no line; an agent reads code points. A human reading the same text in a terminal could be misled.
- **L2.** Unicode spaces other than U+0020 (NBSP, U+3000, …) render raw, so a name ending in NBSP looks like one ending in a space. Changing that would break byte identity for ordinary names.
- **L3.** A form-1 path may still contain ` → `, `, ` or `` ` ``, so a reader splitting a line by those separators can mis-split. That is no line forgery and is unchanged from today.
- **L4.** Caller-echoed non-path text (search queries, tool arguments other than paths) is out of scope.
- **L5.** `find_related`'s header and the stale-source line keep `_header_scalar` (escaped, unquoted, not injective). They are one-line already and not a handle.
- **L6.** The rule changes refusal prose for paths with a character in `T`. Nothing parses prose; the `MCP-REFUSAL` line is unchanged.

## Risks

- Missing a site. Mitigation: the inventory above plus the D6 matrix, which fails on any tool that prints a forged line.
- A golden or fixture changing. Every existing golden uses ordinary paths; any diff in them is a bug in this change, not a fixture update.
