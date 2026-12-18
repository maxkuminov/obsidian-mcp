Refs #442 (part A). Read `proposal.md`, `design.md` (D1–D5, L1–L3) and `specs/` first. One implementer. PR B (`escape-rendered-paths`, branch `wt-442-path-escape`) is parked: do not import from it or assume a path renderer exists.

**Base check:** `git log --oneline | grep -m1 '#459'` finds the Authlib/joserfc commit, and `openspec/changes/refusal-sentinel-line-safe/` exists. No migration, no setting, no new refusal code, no tool schema, description or instructions change.

## 1. Sentinel (`src/services/refusals.py`)

- [ ] 1.1 `LINE_SAFE_ESCAPE_SET` (D1) and `line_safe_text(serialized: str) -> str` (D2 substitution), plus `line_safe_json(obj, **kwargs)` = `line_safe_text(json.dumps(obj, ensure_ascii=False, **kwargs))`. The module keeps importing nothing from the application.
- [ ] 1.2 `sentinel_line` uses `line_safe_json(..., separators=(",", ":"))`. The field order is unchanged.
- [ ] 1.3 Unit tests:
  - the four sentinel scenarios;
  - a property test: for payloads drawn from Unicode scalars, `S` and isolated surrogates (never a high-low pair), `json.loads` round-trips the payload, the line holds no `splitlines` break, and it is byte-identical to the old `json.dumps` output whenever no character of `S` occurs.

## 2. Structured-result text block (D4)

- [ ] 2.1 Context7 check against `mcp==1.30.0`: confirm `FuncMetadata.convert_result` and `_convert_to_content` behave as in design.md. Choose seam 1 or 2 and record it in design.md D4.
- [ ] 2.2 Implement the seam at the registration layer in `src/mcp_server/server.py`. It runs after `_tracked`, rewrites only the text block via `line_safe_text`, and covers every tool whose output model is set.
- [ ] 2.3 End-to-end tests through the in-process MCP client session (not the model alone):
  - the five behaviour scenarios;
  - the `tools/list` fixture equality;
  - the usage row for a refused `read_note` is classified as before.

## 3. Refusals carrying canonical paths

- [ ] 3.1 A task-tool refusal and a partial `move_note` whose path runs through a symlinked folder whose target's name holds U+2028 / U+0085. Assert the sentinel is the last `splitlines()` line and decodes to the canonical path.

## 4. Gates

- [ ] 4.1 `pytest tests` and `make test-integration` (container `omcp-it-442`, port 55442). Every existing golden and fixture unchanged.
- [ ] 4.2 `openspec-verifier`, then adversarial Codex (`-m gpt-6.3-astra`, read-only): the refusal contract is a mandatory trigger.
- [ ] 4.3 After deploy: `read_note` on an ordinary note and a refused `read_note` against the live server, checking the text block and the sentinel. Record which tools were called.

## 5. Docs and archive (last commits of the branch)

- [ ] 5.1 `docs/architecture/rate-limits.md`, "One caller-visible refusal shape": the line-safety rule, the escape set and byte identity. A short note in `docs/architecture/vault-tools.md` on `read_note`'s text block.
- [ ] 5.2 CLAUDE.md key-decision line (the sentinel and structured text are line-safe; prose is not, see #442 part B). README / CHANGELOG release note.
- [ ] 5.3 `openspec archive refusal-sentinel-line-safe -y`.
