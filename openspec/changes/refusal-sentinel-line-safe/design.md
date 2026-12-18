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

**Decode-equality domain.** `json.loads(line_safe_json(x)) == x` holds for values whose strings are Unicode scalar values plus *isolated* surrogate code points. That is the domain a `surrogateescape` decode produces (U+DC80–U+DCFF, never a pair). Adjacent high-low surrogate pairs are excluded: JSON decoding joins `\ud83d\ude00` into U+1F600. Unescaped, that pair already breaks UTF-8 encoding today, so excluding it removes no behaviour.

No other byte changes: non-ASCII letters, emoji and CJK stay as UTF-8, as before.

### D3. The sentinel

`sentinel_line` = `f"{SENTINEL} " + line_safe_json(refusal.as_payload(), separators=(",", ":"))`.

- Field order is unchanged (no `sort_keys`).
- `render`, `has_sentinel`, idempotency and the `read_note` budget are unchanged in code.
- The rendered line contains no line break of any kind, so after `render` the sentinel is the last element of `str.splitlines()` as well as of `split("\n")`.

### D4. The JSON text block of model-valued results

**Which tools.** Only those whose text block is JSON text: a pydantic model return type with `wrap_output` false. Measured on `mcp==1.30.0` (Codex round 2, and the registration table):

| Return shape | Count | `output_model` | `wrap_output` | Text block |
| --- | ---: | --- | --- | --- |
| `ReadNoteResult` | 1 | set | false | `pydantic_core.to_json(model, indent=2)` |
| `str` | 31 | set (`{"result": str}`) | true | the prose itself |
| `read_file` (content blocks) | 1 | absent | false | the blocks |

The string tools are **excluded**. Their text is prose, not JSON, `json.loads(text)` was never valid for them, and escaping it would be part B's behaviour (L3). The set is the literal `LINE_SAFE_JSON_TEXT_TOOLS = frozenset({"read_note"})` in `src/mcp_server/server.py`. A test asserts it equals the registered tools with `output_model is not None and not wrap_output`, so a new model-valued tool fails CI until someone decides.

**How.** A `FuncMetadata` subclass, `LineSafeJsonTextMetadata`, whose `convert_result` calls `super().convert_result(result)` and then, on the `(unstructured, structured)` tuple:

- replaces each `TextContent.text` with `refusals.line_safe_text(text)`;
- returns the tuple unchanged otherwise, including when `result` is already a `CallToolResult`.

The output-model validation inside `super()` runs unchanged, a direct `mcp.call_tool` still receives the pair, and `structuredContent` is the object `super()` built. Direct assignment to `fn_metadata.convert_result` is rejected by pydantic, so `_install_line_safe_json_text(server)` replaces `tool.fn_metadata` with an instance of the subclass carrying the same field values (`arg_model`, `output_schema`, `output_model`, `wrap_output`). `Tool.fn_metadata` is an ordinary, non-frozen pydantic field; `_forbid_unknown_arguments` already assigns to `fn_metadata.arg_model` on the same object.

**When.** It runs after the last registration and **unconditionally**, before `_forbid_unknown_arguments`, which then sets `arg_model` on the new object. Both orders are safe, because the replacement copies every field; the fixed order just keeps one shape. It does not depend on `MCP_REJECT_UNKNOWN_ARGUMENTS`.

**Seam confirmed (task 2.1).** In the pinned `mcp==1.30.0` wheel, `Tool.run(convert_result=True)` calls `self.fn_metadata.convert_result(result)` (`tools/base.py:109`), and `FuncMetadata` is a non-frozen pydantic model (`utilities/func_metadata.py:88`). The SDK docs (Context7, v1.30.0) confirm the same split: a model return is structured with a JSON text block, and primitives are wrapped in `{"result": …}`. Implemented as specified.

**Why not `CallToolResult`** (dropped from round 1's options, Codex round 2). Returning one from the registration wrapper changes the shape a direct `call_tool` returns (`tests/test_issue_149_read_note_framing.py:220–225`). It also makes the low-level server skip its normal output validation path. The subclass keeps both.

**Size accounting.** `_response_size` (`tools.py:1317`) measures a model result as `pydantic_core.to_json(result, fallback=str, indent=2)`. It applies `refusals.line_safe_text` to that string, so the logged `response_size` equals the text the client receives. Classification still reads the typed outcome, never the text. Coalesced pre-body refusal rows (`rate_limited`, enforced `slot_timeout`) never pass through `_response_size`: the coalescing template (`tools.py` near :1604) records `response_size=0` by its existing, deliberate contract, which this change leaves alone (Codex implementation round 1, MAJOR, resolved by narrowing the requirement).

**Detecting a bypass.** The end-to-end test wraps the installed subclass's `convert_result` with a counter (monkeypatch on the class) and asserts it ran, besides the exact escaped spelling, decode equality and ordinary-byte identity. An SDK upgrade that stops calling `fn_metadata.convert_result`, or that escapes on its own, therefore still fails the test.

Either way:

- the published output schema, `structuredContent`, the tool's description and the listing fixtures do not change;
- a refusal carried in `error` keeps its text. `read_note`'s body refusals carry a code-only sentinel (`body_refusal(code)`) with the path in the top-level `path` field, so D4 escapes that field and the error prose inside the JSON text while the sentinel stays byte-identical.

### D5. Byte identity is the compatibility contract

For a refusal payload with no character of `S` in any value, the sentinel line is byte-identical to before, and so is every existing refusal golden. For a `read_note` result with no character of `S` in any field, the text block is byte-identical. Only values carrying such a character change, and only in their JSON spelling, never in their decoded value.

**Caller-visible change, stated:** a note whose *content* legitimately holds U+2028, U+2029, U+0085 or a C1 control (for example, text pasted from a PDF) now shows `\u2028` (and so on) in the JSON text block instead of the raw character. The decoded value is identical, and a JSON-parsing client sees no difference. A client that pattern-matches raw text in that block sees the escape. This is the intended fix, accepted (L2).

## Accepted limitations

- **L1.** Result *prose* is not changed here. A path, title or tag with a line break in a refusal's prose, a success line or a listing row still renders raw (PR B, parked on `wt-442-path-escape`). The sentinel stays the last line, so a forged `MCP-REFUSAL` in the prose is never the authoritative one.
- **L2.** The text block's spelling changes for content holding a character of `S` (D5); decoded values do not.
- **L3.** Tools that return plain strings get no text-level change beyond their sentinel line. Their prose is PR B's scope.
- **L4.** The JSON-RPC envelope's `structuredContent` still carries raw U+2028/U+2029/U+0085. That is the transport's own valid JSON, outside this change, and SSE framing splits only on CR, LF and CRLF, so it does not break framing. The shared test harness `h.payload` splits responses with `splitlines` and so breaks on such a value. This change's tests split on `\n` instead and leave the harness unchanged.

## Review record

Carried from the `escape-rendered-paths` spec review (Codex gpt-6.3-astra, round 1):

- **B3**: the sentinel (D3, requirement 1);
- **B4**: the structured text block (D4, requirement 2);
- **m1** in its sentinel form: decode equality on lone surrogates, with no claim for adjacent high-low pairs (requirement 1, scenario);
- **M5** in its PR A form: positive assertions that the escape actually happened, through the real MCP path, not only the model.

Round-1 findings B1, B2, M1, M2, M3 and M4 concern path rendering in prose and stay with PR B.

Spec review, round 2 (Codex gpt-6.3-astra, on this change): FAIL with 1 BLOCKER, 4 MAJOR and 4 MINOR. All nine are folded in:

- **BLOCKER:** D4 scoped to model-valued JSON text results (`read_note`); the 31 wrapped string tools excluded, with a negative control; the hook installed independently of `MCP_REJECT_UNKNOWN_ARGUMENTS`.
- **MAJOR:**
  - the two-path `move_note` scenario replaced by a `move_task` `task_move_incomplete` scenario, plus a `move_note` self-rewrite `concurrent_write` scenario with `path` only;
  - the control-bearing `reason` scenario replaced by a `destination_path` on a valid refusal;
  - the `read_note` refusal scenario is now the real `not_found` response with a code-only sentinel;
  - the `CallToolResult` seam dropped in favour of the delegating `FuncMetadata` subclass.
- **MINOR:**
  - `response_size` measures the escaped text;
  - the read-only OAuth fixture uses the `test_issue_358` oracle semantics;
  - the decode-equality domain is stated in the requirement and in D2;
  - the hook's invocation is instrumented in the client-session test.
