Refs #442 (part A).

PR B, the full path escaping at every render site (`escape-rendered-paths`), is parked on branch `wt-442-path-escape` (spec at 48d253d). This change does not depend on it, presumes no part of it, and introduces no path renderer.

## Why

The `MCP-REFUSAL` line is the one part of a tool result an agent is told to parse: "act on the code, not the prose". The contract is that a refusal *ends* with exactly one sentinel line carrying one-line JSON (`mcp-rate-limits`, "Every refusal raised inside the tool decorator carries one caller-visible structured shape").

`refusals.sentinel_line` (`src/services/refusals.py:353`) serializes the payload with `json.dumps(..., ensure_ascii=False)`, which escapes C0 but emits these characters raw:

- U+0085 (NEL), U+2028 and U+2029, which `str.splitlines` and many line-oriented readers treat as line breaks;
- DEL and the rest of C1;
- lone surrogates.

The payload's `path` and `destination_path` (and `reason`) can hold such a character without the caller ever typing it. A mutable target's path is the canonical one, resolved through any symlinked parent folder, and a task or partial-move refusal carries it. When that happens:

- the "one-line" sentinel spans several lines;
- the text after the separator is chosen by whoever named the folder or file;
- the last line of the result is no longer the sentinel.

So the one machine-readable line can be split, and a forged line can sit after it. A lone surrogate does worse: the result cannot be encoded at all.

The text block the MCP SDK sends beside `read_note`'s structured content has the same defect. FastMCP builds it with `pydantic_core.to_json(model, indent=2)`, which leaves U+0085, U+2028, U+2029 and DEL raw (checked against `mcp==1.30.0`). `title` falls back to the filename stem, and `path`, `content` and `error` (which carries refusal text, sentinel included) are file- or note-derived, so a file name alone can put a standalone forged line into that text. `structuredContent` itself is correct.

Both fixes are escapes *inside JSON text*. Every decoded value stays exactly the same, and ordinary output is byte-identical.

## What Changes

- **One line-safe JSON serializer,** `line_safe_json(obj, **kwargs)`, in `src/services/refusals.py`. That module imports nothing from the application, so no new dependency edge appears. It is `json.dumps(obj, ensure_ascii=False, **kwargs)` followed by replacing each character of the set `S` with `\uXXXX` (lowercase hex). `S` is U+007F–U+009F, U+2028, U+2029 and U+D800–U+DFFF. JSON already escapes C0.
- **The sentinel uses it,** keeping the same separators and field order. A refused result still ends in exactly one sentinel line, which is the last element of `str.splitlines()`. Its JSON decodes to the same payload as before.
- **The JSON text block of model-valued results uses it.** That covers only tools whose text block is JSON text (a model return type without output wrapping), which today means `read_note` alone. Their text gets the same post-serialization escape, applied to exactly the text the SDK produces today. So `json.loads(text) == structuredContent` holds, and the text is byte-identical whenever no character of `S` occurs.
  - The 31 string tools, whose text is prose with a wrapped `{"result": …}` structure, are excluded and unchanged.
  - The hook is a delegating `FuncMetadata` subclass installed after registration, independently of `MCP_REJECT_UNKNOWN_ARGUMENTS`. It runs after `_tracked` has classified the outcome.
  - It changes neither the published output schema (the `tools/list` fixtures stay frozen), nor `structuredContent`, nor the pair a direct `call_tool` returns.
  - The logged `response_size` measures the escaped text.
- **Byte identity for ordinary input.** When no payload value (or, for the text block, no field) contains a character of `S`, the output is byte-identical to before this change. That is a scenario in each requirement.
- No new setting, no migration, no new refusal code, no tool schema, description or instructions change.

## Non-goals (PR B, parked)

- Escaping paths, titles or tags in result **prose** and listing rows. A refusal's prose can still carry a raw line break before the sentinel. Prose is not parsed, and the sentinel stays last, so a forged `MCP-REFUSAL` text in the prose is never the authoritative line. Accepted limitation L1, fixed by PR B.
- The caller round-trip contract for quoted path tokens, and continuation-literal changes.
- Service-layer exception messages.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `mcp-rate-limits`: an added requirement that the sentinel line is serialized line-safely, with its decoded payload, field order and ordinary bytes unchanged.
- `mcp-request-routing`: an added requirement that a structured tool result's text block is line-safe JSON equal in value to `structuredContent` and byte-identical for ordinary values.

## Impact

- **Code:**
  - `src/services/refusals.py`: `line_safe_json`, and `sentinel_line` using it;
  - `LineSafeJsonTextMetadata` and its installer in `src/mcp_server/server.py`;
  - `_response_size` in `src/mcp_server/tools.py`;
  - the `read_note` sentinel budget (`tools.py:2502`) needs no change, because it measures the rendered line.
- **Tests:**
  - sentinel unit tests: separators, C1, DEL and a lone surrogate in `path` / `destination_path` / `reason`; decoded payload equal; field order; last line; ordinary bytes identical across every existing refusal golden;
  - an end-to-end `read_note` through the in-process MCP client, checking the text block's value and line safety and an ordinary read's byte identity;
  - a task refusal and a partial `move_note` with a separator in a symlinked folder's target name.
- **Size:** S. Two small helpers, one `FuncMetadata` subclass with its installer, a one-line size fix, and about twelve test cases. Spec round 2 is folded in (design review record).
- **Docs:** `docs/architecture/rate-limits.md` ("One caller-visible refusal shape": the line-safety rule), `docs/architecture/vault-tools.md` (`read_note`'s text block), and the CLAUDE.md key decision. The release note goes in the GitHub release at tag time.
