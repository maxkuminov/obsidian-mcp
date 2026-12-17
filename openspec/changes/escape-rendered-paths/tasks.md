Refs #442. Read `proposal.md`, `design.md` (inventory, D1–D6, L1–L6) and `specs/` first. One implementer in order, or slices 2–4 in parallel worktrees after slice 1 lands (disjoint by file region; all of them import slice 1).

**Base check:** `git log --oneline | grep -m1 '#454'` finds the `move_task` commit, and `openspec/changes/escape-rendered-paths/` exists. No migration, no new `Settings` field, no new refusal code, no tool schema or description change.

## 1. Renderers (`src/services/rendered_path.py`)

- [ ] 1.1 `TRIGGER` (the set `T`, D1) and `render_path(p)` (D2): unchanged when no character in `T` and no leading `"`, else the JSON literal with lone surrogates as `\uXXXX`.
- [ ] 1.2 `render_line_safe(s)` (D4): escape `T` only, nothing else.
- [ ] 1.3 Unit tests: the byte-identity, injectivity, round-trip (hypothesis or a seeded generator), surrogate and line-terminator scenarios; a test that the escape table equals `change_feed.quote`'s on `T` minus the surrogates.

## 2. Write tools (`src/mcp_server/tools.py`)

- [ ] 2.1 `move_note`: :7118 result, :7140–7144, `_rewrite_failure_warning` preview, :6174, :6324–6349, :6583–6737, `_verify_the_moved_inode`.
- [ ] 2.2 `create_note`, `edit_note`, `delete_note` (incl. the trash `dest`), `set_frontmatter` (not the :7647 `json.dumps` header).
- [ ] 2.3 Shared error helpers: `_precondition_syntax_error`, `_precondition_error`, `_leaf_state_error`, `_frontmatter_defect_error`, `_unmatched_fence_error`, `_hash_unavailable_clause`.
- [ ] 2.4 `write_file`, `delete_file`, `import_from_url`, `request_upload`, `request_download`, `check_upload`, `_vault_context`.
- [ ] 2.5 Task-tool I/O refusals that print `{path}` raw (`_run_task_write` :9326–9388, `_move_read` :9964–9974, `_move_between` :10179) — `render_path`, since they are generic I/O prose, not task rows.

## 3. Read tools (`src/mcp_server/tools.py`)

- [ ] 3.1 `list_notes` (header folder, rows), `list_files`, `get_recent`, `find_orphans`.
- [ ] 3.2 `get_backlinks`, `get_links` (incl. `target_path`), `get_neighborhood` (incl. `via_path`), `find_related` rows and refusals.
- [ ] 3.3 `keyword_search` and `semantic_search` rows; title, tags and excerpts through `render_line_safe`.
- [ ] 3.4 `read_note` notice (:2381–2396) and refusals (:2520–2552); `read_file` notices and refusals (:7662–7730).

## 4. Service-layer messages

- [ ] 4.1 `src/services/vault.py`, `vault_fs.py`, `transfer.py`: every exception message that interpolates a path or name (design inventory, ≈34) uses `render_path`. Check each message's other consumers (logs, `security_events`) still get what their allow-list expects.

## 5. Verification

- [ ] 5.1 The D6 matrix test (`tests/test_rendered_paths_matrix.py`), covering every **raw** row of the inventory.
- [ ] 5.2 `pytest tests` and `make test-integration`; no golden or fixture regenerated.
- [ ] 5.3 Grep check: no remaining f-string in `src/mcp_server/tools.py` interpolates `path`, `rel`, `from_rel`, `to_rel`, `dest`, `file_path`, `target_path` or `row.path` outside `render_path` / the kept forms (attach the residual list with a reason per line to the PR).
- [ ] 5.4 `openspec-verifier`, then the adversarial Codex pass (write-tool output is a mandatory trigger per CLAUDE.md).
- [ ] 5.5 End-to-end against the live server after deploy: `move_note`, `list_files`, `keyword_search` on a scratch file with a line feed in its name; record which tools were called.

## 6. Docs and archive (last commits of the branch)

- [ ] 6.1 `docs/architecture/vault-tools.md`: a "Rendering paths (#442)" section (the rule, why not `_escape_task_path`, the kept forms, L1–L6).
- [ ] 6.2 CLAUDE.md key-decisions bullet; README release note.
- [ ] 6.3 `openspec archive escape-rendered-paths -y`.
