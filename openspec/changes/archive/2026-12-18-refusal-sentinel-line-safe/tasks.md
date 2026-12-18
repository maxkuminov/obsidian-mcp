Refs #442 (part A). Read `proposal.md`, `design.md` (D1–D5, L1–L3, review record) and `specs/` first. One implementer. PR B (`escape-rendered-paths`, branch `wt-442-path-escape`) is parked: do not import from it or assume a path renderer exists.

**Base check:** `git log --oneline | grep -m1 '#459'` finds the Authlib/joserfc commit, and `openspec/changes/refusal-sentinel-line-safe/` exists. No migration, no setting, no new refusal code, no tool schema, description or instructions change.

## 1. Sentinel (`src/services/refusals.py`)

- [x] 1.1 Escape helpers. The module keeps importing nothing from the application.
  - `LINE_SAFE_ESCAPE_SET` (D1);
  - `line_safe_text(serialized: str) -> str` (D2);
  - `line_safe_json(obj, **kwargs)` = `line_safe_text(json.dumps(obj, ensure_ascii=False, **kwargs))`.
- [x] 1.2 `sentinel_line` uses `line_safe_json(..., separators=(",", ":"))`. The field order is unchanged.
- [x] 1.3 Unit tests:
  - a canonical path with U+2028 on a task refusal;
  - `task_move_incomplete` with `path` and `destination_path` holding U+0085, and field order;
  - a valid `task_move_incomplete` whose `destination_path` holds DEL, C1 and U+DCFF;
  - ordinary byte identity;
  - idempotent `render`;
  - a property test over the decode-equality domain (Unicode scalars, `S` and isolated surrogates, never a high-low pair): round trip, no `splitlines` break, byte-identical to the old `json.dumps` whenever no character of `S` occurs.

## 2. Model-valued JSON text block (D4)

- [x] 2.1 Context7 check against `mcp==1.30.0` that `Tool.run(convert_result=True)` calls `self.fn_metadata.convert_result`, and that `FuncMetadata` is a non-frozen pydantic model. Record the finding in design.md D4.
- [x] 2.2 In `src/mcp_server/server.py`, run the installer unconditionally, before `_forbid_unknown_arguments`:
  - `LINE_SAFE_JSON_TEXT_TOOLS = frozenset({"read_note"})`;
  - `LineSafeJsonTextMetadata(FuncMetadata)`, delegating to `super().convert_result` and escaping only `TextContent.text` in the tuple;
  - `_install_line_safe_json_text(server)`.
- [x] 2.3 `_response_size` applies `refusals.line_safe_text` to the model's JSON.
- [x] 2.4 Tests through an in-process MCP client session:
  - the separator title, separator content and real `not_found` scenarios, with the usage classification unchanged;
  - `response_size` equals the client's text length;
  - ordinary byte identity;
  - the `list_files` U+2028 directory negative control (raw text kept, `structuredContent.result` equal to the text);
  - an invocation counter on the installed `convert_result`, run with `MCP_REJECT_UNKNOWN_ARGUMENTS` both true and false (false: a subprocess through the real transport and low-level server, the NEL name, decode equality and ordinary-byte identity);
  - a coalesced rate refusal keeps `response_size` 0: covered, unchanged, by `tests/test_mcp_rate_limits.py::test_the_immediate_row_is_written_from_the_captured_template` (the template is tool-agnostic);
  - a direct `mcp.call_tool` still returns the pair;
  - `LINE_SAFE_JSON_TEXT_TOOLS` equals the registered tools with an output model and no output wrapping.
- [x] 2.5 `tools/list`: the existing `test_issue_358` oracle (ordered names plus full entries against v3) and the v3 fixture tests pass unchanged.

## 3. Refusals carrying canonical paths, end to end

- [x] 3.1 **Deviation:** tested offline below the tool. `open_mutable` proves the canonical path and `_task_refusal` renders it; the full `complete_task` needs the database. A task-tool refusal through a symlinked folder whose target's name holds U+2028: the sentinel is the last `splitlines()` line and decodes to the canonical path.
- [x] 3.2 A `move_note(rewrite_links=true)` self-rewrite `concurrent_write` through the real tool, with the existing offline race injection (`tests/test_write_preconditions_notes.py`): the canonical destination (through an alias, holding U+2029) is in `path`, with no `destination_path` and no `nothing_written`, and the sentinel is last under `split("\n")` and `splitlines()`.

## 4. Gates

- [x] 4.1 `pytest tests --ignore=tests/integration`, and `make test-integration SCHEMA_TEST_CONTAINER=omcp-it-442 SCHEMA_TEST_PORT=55442`. Every existing golden and fixture unchanged.
- [x] 4.2 `openspec-verifier`, then adversarial Codex (`-m gpt-6.3-astra`, read-only). The refusal contract is a mandatory trigger.
- [ ] 4.3 After deploy: `read_note` on an ordinary note and a refused `read_note` against the live server, checking the text block and the sentinel. Record which tools were called. (Done by the supervisor after deploy; result recorded in the PR.)

## 5. Docs and archive (last commits of the branch)

- [x] 5.1 `docs/architecture/rate-limits.md` ("One caller-visible refusal shape"): the line-safety rule, the escape set and byte identity. `docs/architecture/vault-tools.md`: `read_note`'s JSON text block.
- [x] 5.2 CLAUDE.md key-decision line. **Deviation:** the release note goes in the GitHub release at tag time, because the repo has no CHANGELOG file.
- [x] 5.3 `openspec archive refusal-sentinel-line-safe -y`, at the end only, on instruction.
