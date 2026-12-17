## Context

Line references are at 2a482ba (#454, `move_task`).

A path reaches a result in one of three ways:

- **Vault-enumerated.** Read from the filesystem or the index: listings, search rows, backlink sources, stale index rows, stored upload paths, resolved symlink targets, generated trash names. The file name alone controls these bytes.
- **Canonical.** A mutable target's `rel` (and `from_rel`, `to_rel`, `target.rel`, `source.rel`, `destination.rel`) is `(resolved_parent / name)` relative to the root (`vault.py:1718–1747`). When a parent folder is a symlink alias, `rel` holds the *target* folder's name, which the caller never typed.
- **Caller-echo.** The argument string exactly as passed.

`_mutable_parts` (`vault.py:1614`) refuses NUL only, so all three can hold `\n`, `\r`, U+2028, U+0085 or any other control character.

**No site is deferred.** The spec review (Codex, round 1, B1/B2) showed that a cut by message *kind* (success lines only, or no refusals, or no service exceptions) leaves vault-sourced paths raw, because canonical and enumerated paths appear in refusals and in service exceptions too. A cut by *provenance* (defer only proven caller echoes) would be safe, but proving each echo costs more than wrapping it in `render_path`. Every site is therefore in scope, and there is no deferred-echo limitation.

## Inventory

Status: **raw** (changes here), **safe** (one line and unambiguous; kept), **line-safe** (one line, not injective; kept). Source: E = enumerated, C = canonical, A = caller echo.

| Site | Where (tools.py unless noted) | Source | Status |
| --- | --- | --- | --- |
| `move_note` success line, hash suffix kept | :7118, :7140–7144, :7156–7163 | C | raw (#442) |
| `move_note` partial-success preview | :6082–6112 `_rewrite_failure_warning` | E | raw |
| `move_note` preflight refusals naming other notes | :5833, :6174 (stale index row), :6583, :6618–6619, :6645, :6688–6693 | E | raw |
| `move_note` open/read/exists refusals | :6324–6349, :6734–6737 | A, C | raw |
| `move_note` verification failures | :4335–4383 `_verify_the_moved_inode` | C | raw |
| cross-mount move refusal | `vault.py:2942` `MountBoundary` | C | raw |
| `create_note` | :4705, :4714, :4726 | A, C | raw |
| `edit_note` result and refusals | :5570–5758 | A, C | raw |
| `edit_note` dry-run diff labels | :5729–5730 `fromfile=path, tofile=path` | A | raw |
| `delete_note` | :7231–7335 (trash `dest`) | A, E | raw |
| `set_frontmatter` | :7474–7625 | A, C | raw |
| shared precondition, leaf, fence and hash-clause errors | :3983–4104, :4252–4256, :4425, :4489, :4585 | A, C | raw |
| `read_file` base64 header | :7647 `json.dumps(path)` (`_base64_payload`) | A | safe |
| `read_file` text header | :7719 `json.dumps(path)` | A | safe |
| `read_file` notices, continuation, refusals | :7662–7677, :7712, :7730 | A | raw |
| `write_file` | :7829–7910 | A, C | raw |
| `delete_file` | :8602–8701 (trash `dest`) | A, E | raw |
| `list_files` (file and directory branches) | :7949, :7954 | E | raw |
| `request_upload`, `request_download` | :8143–8184, :8360–8384 | A, C | raw |
| `check_upload` (every status, `unknown` prints it twice) | :8276–8340 `row.path` | E (stored) | raw |
| `import_from_url` (incl. `PostPublishFailure`) | :8459–8560; `transfer.py:2094` | A, C | raw |
| `_vault_context` | :8012–8020 | A | raw |
| `list_notes` header and rows (plain and windowed) | :2782–2815 | A / E | raw |
| `get_recent` rows (plain and windowed: path, title, tags) | :2891, :2924 | E | raw |
| `find_orphans` header and rows | :5383, :5389 | A / E | raw |
| `get_backlinks` (path, title, excerpt) | :4761–4796 | E | raw (excerpt flattens `\n` only) |
| `get_links` (path, title, `target_path`, excerpt) | :4834–4931 | E | raw |
| `get_neighborhood` (path, title, tags, `via_path`) | :4971–5077 | E | raw |
| `find_related` rows and refusals | :5182, :5201, :5318 | E | raw |
| `keyword_search` rows (title, path, tags) | :2269 | E | raw (snippet already `_one_line`) |
| `semantic_search` rows | :2995 | E | raw |
| `read_note` truncation notice and continuation | :2381–2396 | A | raw |
| `read_note` refusals | :2520–2552 | A | raw |
| `read_note` structured fields (`path`, `title`, …) | `read_result.py`; FastMCP text block | E (title) | **raw separators in the text block** (B4) |
| `MCP-REFUSAL` sentinel `path`, `destination_path` | `refusals.py:353` | C | **raw separators** (B3) |
| task-tool I/O refusals | :9326–9388, :9964–9974, :10179 | A, C | raw |
| task-tool rows and prose | `_escape_task_path`, `_echo_path`, `task_render.py:211,356,593` | E, C | safe (kept) |
| `move_task` completion calls | :9776 `_move_arg` (`json.dumps`, ASCII) | C | safe |
| `hybrid_search`, `rerank=true` rows | :3315 `q(...)` | E | safe |
| `get_changes` | `change_feed.py:773–775` | E | safe |
| `find_related` header, stale-source line | `_header_scalar` (:764) | A / E | line-safe (kept, L5) |
| symlink refusals (resolved target) | `vault.py:1769–1773`, `_link_target_label` :1843 | E | raw |
| canonical-path exceptions | `vault.py:583–3161` (traversal, hidden, not-found, `File changed while editing`, `VaultRootMismatch` :1517) | A, C | raw |
| `vault_fs.py` messages | :418–2769 (symlink, not regular, replaced, target exists/disappeared/changed, capture changed) | A, C | raw |
| trash rollback recovery | `vault_fs.py:2863–2865` (`{trash_dir}/{created}`, nested `{exc}`) | E | raw |
| `transfer.py` messages | incl. `PostPublishFailure` :2094 | C | raw |

About 160 interpolations in `tools.py` and about 70 messages (107 source lines) in `src/services/`.

`OSError` interpolations need nothing: `OSError.__str__` prints the filename with `repr`, which escapes controls (checked). `VaultFSError` and `ValueError` messages composed by this code do not do that, and a nested `{exc}` of those types carries whatever its own message holds. They are fixed where they are composed (D5), so nesting is then safe.

## Decisions

### D1. The trigger set `T`

`T` is:

- U+0000–U+001F: C0, including `\t \n \v \f \r` and U+001C–U+001E, which `str.splitlines` treats as line breaks;
- U+007F, DEL;
- U+0080–U+009F: C1, including U+0085 NEL;
- U+2028 and U+2029;
- U+D800–U+DFFF, the lone surrogates a `surrogateescape` decode of a non-UTF-8 name produces. A raw surrogate fails at the protocol layer.

That covers every line terminator in Unicode and in `str.splitlines` (Codex confirmed it). It is exactly what `change_feed.quote` escapes beyond `"` and `\`, plus the surrogates, which `json.dumps(..., ensure_ascii=False)` passes through raw (checked).

### D2. Two forms, chosen per path

`render_path(p)`:

1. If `p` holds no character in `T` and does not start with `"`, return `p`.
2. Otherwise, return `change_feed.quote(p)` with every surrogate code point also written as `\uXXXX` (lowercase hex). The result is one JSON string literal, quotes included.

**Injective on the filesystem domain.** That domain is strings of Unicode scalar values plus isolated surrogates, which is what `os.fsdecode` with `surrogateescape` produces: each surrogate is U+DC80–U+DCFF, and never a high-low pair.

- Form 1 never starts with `"`, and form 2 always does.
- Form 2 decodes with `json.loads` to `p`.
- An adjacent high-low surrogate pair would decode to one scalar (`"\ud83d\ude00"` → 😀). Such strings are outside the domain, and the property is not claimed for them (m1).
- Paths that the existing UTF-8 admission guards refuse as arguments (`is_encodable`) can be *displayed* but not passed back. They are display-only, as today.

**Byte-identical per field.** A path with no character in `T` that does not start with `"` renders exactly as today, including backslashes, backticks, NBSP, U+3000 and all non-ASCII letters.

### D3. Why not reuse `_escape_task_path`

It stays the task tools' rule. It covers every `splitlines` separator and protects the backtick delimiter, so it is adequate there. As the generic rule it is wrong for three reasons:

- It always escapes `\` and `` ` ``, and every Unicode whitespace character other than U+0020. Ordinary names would change: CJK names with U+3000, Windows-origin names with a backslash.
- It leaves non-whitespace C0 controls, DEL and most of C1 raw.
- Its output carries no marker that it was escaped. Injectivity comes from always escaping, and that is exactly what costs byte identity.

### D4. Line-safe note text beside a path

`render_line_safe(s)` replaces each character of `s` that is in `T` with the escape `render_path` uses for it, and changes nothing else. It applies to the title, each tag and the link excerpt printed in the same row as a path.

- It is not injective. Those fields are display text, never a handle.
- Titles must be covered: `note_title` falls back to the filename stem, so a stem title holds the same line feed as the path.
- `_link_excerpt` keeps its `\n` → space flattening. `render_line_safe` runs after it and catches `\r`, U+2028 and the rest.

### D5. Service-layer messages

Messages composed in `src/services/` that interpolate a path, a name, a resolved target, a trash location or a canonical `rel` call `render_path` when they are composed. The helper lives in `src/services/rendered_path.py` and imports nothing from the MCP layer. Each message's other consumers (log lines, `security_events`) are checked against their allow-list. A security event that records the path as a field keeps the raw value in that field; only the prose changes.

### D6. The caller round-trip contract (M1)

- A path token in a result is the output of `render_path`. If it begins with `"`, the caller JSON-decodes it **exactly once**. Otherwise the caller uses it verbatim.
- Tools keep accepting the original path string. The server **never** decodes a path argument: a quoted token passed back undecoded names a different file, or none.
- Structured fields (`read_note`'s `path`, the sentinel's `path`) carry the original value.
- Display-only and abbreviated fields are not reusable handles: titles, the `_header_scalar` headers, and the task tools' cut echoes.
- **Directories.** `list_files` renders a directory row's token as `render_path(dir + "/")`, which is byte-identical for ordinary names. The decoded value, trailing slash included, is accepted by `list_files(folder=…)`.
- **Agent-visible guidance.** One sentence goes into `SERVER_INSTRUCTIONS`, after the lead (1,897 + about 100 ≤ 2,000): "A path shown in double quotes is a JSON string: decode it once before passing it to a tool." The vault-tools note documents the full contract. Tool descriptions do not change, so the listing fixtures stay frozen.

### D7. Continuation argument literals (M1)

The three continuation templates (`tools.py:2385`, `:2396`, `:7677`) supply their own quotes: `read_note(path="{path}", …)`. They render the argument with `continuation_arg(p)`:

- `"` + `p` + `"` when `p` holds no character in `T`, no `"` and no `\`. This is byte-identical to today;
- otherwise `render_path`'s JSON literal of `p`. For a path starting with `"` or holding `T` that is form 2 itself; for a path that only holds an inner `"` or `\`, it is the JSON literal as well, never a bare raw path.

So the example is always a valid argument literal and never double-quoted. **Exception to byte identity:** an ordinary path holding a `"` or `\` (not at the start) changes in these three notices. Today's form there is not a valid literal (`read_note(path="a"b.md"`), so this is a fix. It is accepted and stated in the spec.

### D8. Line-safe JSON text (B3, B4)

`line_safe_json(obj)` is `json.dumps(obj, ensure_ascii=False, separators=…)` followed by escaping U+007F–U+009F, U+2028, U+2029 and surrogate code points as `\uXXXX`. Output stays valid JSON, `json.loads` returns the same value, and ordinary non-ASCII is unchanged. JSON already escapes C0.

- **Sentinel.** `refusals.sentinel_line` uses it, with the same separators and the same field order. A refused result therefore still ends in exactly one sentinel line, and `str.splitlines()[-1]` is that line.
- **Structured results.** The text block FastMCP sends beside `read_note`'s `structuredContent` is produced through the same escaping, with `json.loads(text) == structuredContent`. The seam is in `src/mcp_server/server.py`: the tool returns the model, and its text serialization is overridden or post-processed at the one place FastMCP converts it. The implementer confirms the seam against the installed SDK with a Context7 check before writing it. It applies to every tool with a structured return type; `read_note` is the only one today.

### D9. How it is checked (M5)

A site-by-site matrix, not a static guard. For each **raw** inventory row it creates the condition that makes the site print (success, partial success, each refusal branch, each listing branch, windowed listings, every stored `check_upload` status, secondary paths such as trash destinations and `via_path`, symlinked-parent canonical paths, resolved symlink targets, titles and tags set independently). The file names use real `\n`, `\r`, U+2028, U+0085 and ESC, each followed by a forged tail. The test asserts:

- the exact expected rendered token appears, with its expected count, at that site;
- the result contains no raw character of `T` except the LF the tool itself uses as a line separator;
- the result's `splitlines()` boundaries and the surrounding output equal a control run with an ordinary name of the same shape (the token substituted);
- for refusals, the last line is the sentinel and the sentinel decodes to the original path.

A listing-to-read round trip uses coexisting look-alike files: `a<LF>b.md`, `a\nb.md` (literal backslash) and `"a\nb.md"` (literal quotes). It decodes each `list_files` / `keyword_search` token per D6 and calls `read_note` with it, which must return the right file each time.

## Accepted limitations

- **L1.** Bidi controls and zero-width characters render raw. They break no line, and an agent reads code points. A human reading the text in a terminal could be misled.
- **L2.** Unicode spaces other than U+2028/U+2029 (NBSP, U+3000, …) render raw, so a name ending in NBSP looks like one ending in a space.
- **L3.** A form-1 path may contain ` → `, `, ` or `` ` ``, so a reader that splits a line on those can mis-split. That is no line forgery, and it is unchanged from today.
- **L4.** Non-path text the caller wrote (search queries echoed in headers) is out of scope.
- **L5.** `find_related`'s header and the stale-source line keep `_header_scalar`: one line, not injective, not a handle.
- **L6.** Prose changes only for affected values; nothing parses prose. The sentinel's decoded values are unchanged.
- **L7.** A path that the existing admission guards refuse as an argument (unencodable) is display-only: it renders, but cannot be passed back.

## Review record

Spec review, Codex gpt-6.3-astra round 1: FAIL, 4 BLOCKER, 5 MAJOR, 1 MINOR. All ten are folded in:

- B1, B2: full scope, no kind-based cut (Context, inventory);
- B3, B4: D8;
- M1: D6, D7;
- M2: inventory rows for the diff labels and the corrected attribution of :7647;
- M3: spec scenario;
- M4: spec byte-identity requirement;
- M5: D9;
- m1: D2.

## Risks

- Missing a site. The inventory plus D9's positive assertions per site guard against it; a site the matrix does not reach is listed in the PR with its reason.
- A golden or fixture changing. Every existing golden uses ordinary values, so any diff in them is a bug in this change, not a fixture update.
- The structured-text seam (D8) depends on the SDK's conversion path. If no clean seam exists, the fallback is to return the SDK's `CallToolResult` with both blocks set explicitly, and the decision is recorded in this design before the code lands.
