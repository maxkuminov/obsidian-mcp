## Context

Line references are at d8dcbb0 (origin/main after #457, #458 and #459).

- **The sentinel.** `refusals.sentinel_line` (`src/services/refusals.py:346–355`) returns `MCP-REFUSAL ` + `json.dumps(refusal.as_payload(), ensure_ascii=False, separators=(",", ":"))`. `as_payload` emits fields in declaration order: `code`, `scope`, `limit`, `limit_unit`, then `path`, `destination_path`, `source_id`, `destination_id`, `reason`, `current_hash`, `cap_name`, `cap_bytes`, `nothing_written`, then `retry_after_seconds`.
- **`render`** (`:365`) appends `"\n" + sentinel_line(...)`.
- **`has_sentinel`** (`:358`) tests whether the text after the last `\n` starts with the sentinel. `render`'s idempotency relies on it.
- **`read_note_impl`** sizes its error prose with `len(refusals.sentinel_line(...)) + 1` (`src/mcp_server/tools.py:2502`). It measures the rendered line, so a longer escaped line is budgeted automatically.
- **Structured results** (`mcp==1.30.0`, `server/fastmcp/utilities/func_metadata.py`): `convert_result` returns `(unstructured, structured)`, where `unstructured = _convert_to_content(result)`.
  - For a model, that is one `TextContent` holding `pydantic_core.to_json(result, fallback=str, indent=2)`.
  - `structured = output_model.model_validate(result).model_dump(mode="json", by_alias=True)`.
  - A returned `CallToolResult` is passed through after the output model validates its `structuredContent`.
  - `read_note` is the only tool with a structured return type (`ReadNoteResult`).

### Measured (local, the pinned SDK and pydantic-core)

- `json.dumps({"p": "a\u2028\x85\udcff"}, ensure_ascii=False)` keeps U+2028, U+0085 and the lone surrogate raw.
- `pydantic_core.to_json({"x": "a\u2028b\x85c\x7fd\u2029e\x1bf"}, indent=2)` keeps U+2028, U+0085, DEL and U+2029 raw, and escapes ESC.
- `pydantic_core.to_json` of a lone surrogate raises `PydanticSerializationError`. `read_note` already refuses or omits unencodable values before they reach the model (`read_result.py`, the "belt and braces" check), so the text block never sees one. `S` still includes surrogates for uniformity.

## Decisions

### D1. The escape set `S`

`S` = U+007F–U+009F (DEL and C1, including NEL), U+2028, U+2029, U+D800–U+DFFF.

- Together with JSON's own escaping of U+0000–U+001F, no character that `str.splitlines` treats as a line break can appear raw in the output: `\n \r \v \f`, U+001C–U+001E, U+0085, U+2028, U+2029.
- DEL and the rest of C1 are included because they are invisible controls with no business in a machine line, and `change_feed.quote` already escapes exactly that set. Here that is a consistency choice, not a dependency.
- Surrogates are included because a raw lone surrogate makes the whole result unencodable.

### D2. Escape after serialization, inside string literals only

`line_safe_json` serializes first, then substitutes each character of `S` with `\u` + four lowercase hex digits.

Why this is sound: in JSON text produced by `json.dumps` / `pydantic_core.to_json`, every character outside string literals is ASCII structure or ASCII whitespace. A character of `S` can therefore only occur **inside** a string literal. There, `\uXXXX` is a valid escape that decodes to the same code point. So `json.loads(line_safe_json(x)) == json.loads(json.dumps(x, ensure_ascii=False))` for every `x` that serializes, and the substitution is the identity when no character of `S` occurs.

No other byte changes: non-ASCII letters, emoji and CJK stay as UTF-8, as before.

### D3. The sentinel

`sentinel_line` = `f"{SENTINEL} " + line_safe_json(refusal.as_payload(), separators=(",", ":"))`.

- Field order is unchanged (no `sort_keys`).
- `render`, `has_sentinel`, idempotency and the `read_note` budget are unchanged in code.
- The rendered line contains no line break of any kind, so after `render` the sentinel is the last element of `str.splitlines()` as well as of `split("\n")`.

### D4. The structured-result text block

The text block is produced as `line_safe(pydantic_core.to_json(result, fallback=str, indent=2).decode())`, where `line_safe` is D2's substitution on already-serialized text: the exact bytes the SDK produces today, with `S` escaped. `structuredContent` is untouched.

**Where.** At the conversion boundary, after `_tracked` and the tool body have run, so usage classification (`ReadNoteResult._body_outcome`) sees the model exactly as today. Two acceptable seams; the implementer chooses after a Context7 check against the pinned SDK and records the choice here:

1. **Preferred:** a `FuncMetadata.convert_result` wrapper installed for tools whose output model is set (today: `read_note`), at the same registration layer that already post-processes tools (`_forbid_unknown_arguments`, `server.py:1964`). It replaces the `TextContent.text` of the `(unstructured, structured)` pair and nothing else.
2. A `CallToolResult` built by the registration wrapper with both blocks set explicitly, **only if** the output schema published in `tools/list` stays byte-identical (`tests/fixtures/tools_list_full_v3.json` and `tools_list_readonly_oauth.json` unchanged) and the SDK still validates `structuredContent`.

Either way:

- the published output schema, `structuredContent`, the tool's description and the listing fixtures do not change;
- a refusal carried in `error` keeps its text, and its sentinel line, already escaped by D3, is unchanged by D4 because it holds no character of `S`;
- SDK 2.x: the seam is covered by a test that fails if the SDK stops calling it (the end-to-end test asserts the escape actually happened), so an upgrade cannot silently drop it.

### D5. Byte identity is the compatibility contract

For a refusal payload with no character of `S` in any value, the sentinel line is byte-identical to before, and so is every existing refusal golden. For a `read_note` result with no character of `S` in any field, the text block is byte-identical. Only values carrying such a character change, and only in their JSON spelling, never in their decoded value.

**Caller-visible change, stated:** a note whose *content* legitimately holds U+2028, U+2029, U+0085 or a C1 control (for example, text pasted from a PDF) now shows `\u2028` (and so on) in the JSON text block instead of the raw character. The decoded value is identical, and a JSON-parsing client sees no difference. A client that pattern-matches raw text in that block sees the escape. This is the intended fix, accepted (L2).

## Accepted limitations

- **L1.** Result *prose* is not changed here. A path, title or tag with a line break in a refusal's prose, a success line or a listing row still renders raw (PR B, parked on `wt-442-path-escape`). The sentinel stays the last line, so a forged `MCP-REFUSAL` in the prose is never the authoritative one.
- **L2.** The text block's spelling changes for content holding a character of `S` (D5); decoded values do not.
- **L3.** Tools that return plain strings get no text-level change beyond their sentinel line. Their prose is PR B's scope.

## Review record

Carried from the `escape-rendered-paths` spec review (Codex gpt-6.3-astra, round 1):

- **B3**: the sentinel (D3, requirement 1);
- **B4**: the structured text block (D4, requirement 2);
- **m1** in its sentinel form: decode equality on lone surrogates, with no claim for adjacent high-low pairs (requirement 1, scenario);
- **M5** in its PR A form: positive assertions that the escape actually happened, through the real MCP path, not only the model.

Round-1 findings B1, B2, M1, M2, M3 and M4 concern path rendering in prose and stay with PR B.
