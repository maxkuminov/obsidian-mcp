Refs #442. Read `proposal.md`, `design.md` (inventory, D1–D9, L1–L7, review record) and `specs/` first.

**Base check:** `git log --oneline | grep -m1 '#454'` finds the `move_task` commit, and `openspec/changes/escape-rendered-paths/` exists. No migration, no new `Settings` field, no new refusal code, no tool schema or description change.

**Optional split into two PRs, each safe on its own** (neither depends on the other, and neither regresses anything):

- **PR A (slice 1 + its tests):** line-safe JSON for the sentinel and the structured text block (D8). Small, self-contained, one serializer helper.
- **PR B (slices 2–6):** the renderers, every text site, the round-trip contract and continuation literals.

#442 closes with PR B. If shipped as one PR, do slice 1 first.

## 1. Line-safe JSON (D8)

- [ ] 1.1 `line_safe_json(obj, **json_kwargs)` in `src/services/rendered_path.py`: `json.dumps(ensure_ascii=False)`, then `\uXXXX` for U+007F–U+009F, U+2028, U+2029 and surrogates.
- [ ] 1.2 `refusals.sentinel_line` uses it, with the same separators and field order.
- [ ] 1.3 The structured-result text block for `read_note`: find the seam where FastMCP converts the returned model to text (Context7 check against the installed SDK version first). Emit the line-safe text with `json.loads(text) == structuredContent`. Record the seam, or the `CallToolResult` fallback, in `design.md` D8.
- [ ] 1.4 Tests: sentinel with U+2028/U+0085/U+2029 in `path` and `destination_path` (task refusal, partial move). Assert the decoded values, field order, last-line sentinel and ordinary bytes unchanged. Also test the `read_note` text block through the real MCP call path, not only the model.

## 2. Renderers (`src/services/rendered_path.py`)

- [ ] 2.1 `TRIGGER` (D1), `render_path` (D2), `render_line_safe` (D4), `continuation_arg` (D7).
- [ ] 2.2 Unit tests:
  - byte identity;
  - injectivity and round trip over the filesystem domain (scalar strings plus isolated U+DC80–U+DCFF; no high-low pairs);
  - U+DCFF separately;
  - every line terminator;
  - the escape table equals `change_feed.quote`'s on `T` minus the surrogates.

## 3. Write tools and shared errors (`src/mcp_server/tools.py`)

- [ ] 3.1 `move_note`:
  - the success line, keeping the hash suffix;
  - :7140–7144;
  - the `_rewrite_failure_warning` preview;
  - preflight refusals at :5833, :6174, :6583, :6618–6619, :6645, :6688–6693;
  - :6324–6349 and :6734–6737;
  - `_verify_the_moved_inode`.
- [ ] 3.2 `create_note`, `edit_note` (incl. the dry-run `fromfile`/`tofile` labels at :5729–5730), `delete_note` (incl. trash `dest`), `set_frontmatter`.
- [ ] 3.3 `_precondition_syntax_error`, `_precondition_error`, `_leaf_state_error`, `_frontmatter_defect_error`, `_unmatched_fence_error`, `_hash_unavailable_clause`.
- [ ] 3.4 `write_file`, `delete_file`, `import_from_url`, `request_upload`, `request_download`, `check_upload` (every status, both occurrences in `unknown`), `_vault_context`.
- [ ] 3.5 Task-tool I/O refusals: `_run_task_write` :9326–9388, `_move_read` :9964–9974, `_move_between` :10179.

## 4. Read tools (`src/mcp_server/tools.py`)

- [ ] 4.1 `list_notes` (header folder; plain and windowed rows), `list_files` (file rows; directory rows as `render_path(dir + "/")`), `get_recent` (both branches), `find_orphans`.
- [ ] 4.2 `get_backlinks`, `get_links` (incl. `target_path`), `get_neighborhood` (incl. `via_path`), `find_related` rows and refusals.
- [ ] 4.3 `keyword_search` and `semantic_search` rows. Titles, tags and excerpts go through `render_line_safe` in every row listed in the spec.
- [ ] 4.4 `read_note` notices and refusals, and `read_file` notices and refusals. The three continuation templates use `continuation_arg`.

## 5. Service-layer messages

- [ ] 5.1 `src/services/vault.py`:
  - traversal, hidden, not-found, `File changed while editing`;
  - the symlink refusal and `_link_target_label`;
  - `VaultRootMismatch`, `MountBoundary`.
- [ ] 5.2 `src/services/vault_fs.py`: every `UnsafePath`, `Conflict` and `CaptureChanged` message naming a path or name, and the trash rollback recovery message (`{trash_dir}/{created}`).
- [ ] 5.3 `src/services/transfer.py` (incl. `PostPublishFailure`) and the task services' messages that name a path.
- [ ] 5.4 For each changed message, check its log and `security_events` consumers. Structured fields keep the raw value; only the prose changes.

## 6. Contract and guidance

- [ ] 6.1 One sentence in `SERVER_INSTRUCTIONS` (D6). Keep the `test_issue_343_tool_metadata.py` caps and lead checks green.
- [ ] 6.2 Grep check: no f-string in `src/mcp_server/tools.py` or the listed services interpolates a path-bearing name outside `render_path` or the kept forms. Attach the residual list, with a reason per line, to the PR.

## 7. Verification

- [ ] 7.1 The D9 matrix (`tests/test_rendered_paths_matrix.py`), one case per **raw** inventory row and branch, with positive token and count assertions.
- [ ] 7.2 The listing-to-read round trip with the three look-alike names, the undecoded-token negative case, and the directory-token case.
- [ ] 7.3 `pytest tests` and `make test-integration`. No golden or fixture regenerated.
- [ ] 7.4 `openspec-verifier`, then the adversarial Codex pass (`-m gpt-6.3-astra`, read-only). Write-tool output and the refusal contract are mandatory triggers.
- [ ] 7.5 End-to-end against the live server after deploy: `move_note`, `list_files`, `keyword_search` and `read_note` on a scratch file with a line feed in its name. Record which tools were called.

## 8. Docs and archive (last commits of the branch)

- [ ] 8.1 `docs/architecture/vault-tools.md`: a "Rendering paths (#442)" section covering the rule, the caller contract, why not `_escape_task_path`, the kept forms and L1–L7.
- [ ] 8.2 CLAUDE.md key-decisions bullet; README release note (the instructions sentence, and the continuation-literal exception).
- [ ] 8.3 `openspec archive escape-rendered-paths -y`.
