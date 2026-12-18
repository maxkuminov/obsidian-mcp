## ADDED Requirements

### Requirement: The JSON text block of a model-valued tool result SHALL be line-safe and equal in value to its structured content

This requirement covers the tools whose result text is JSON text: a tool whose return type is a pydantic model, with `wrap_output` false. Today that is `read_note` (`ReadNoteResult`) alone. The set SHALL be named explicitly in the code, and a test SHALL fail if it differs from the registered tools with an output model and no output wrapping.

For each such tool, the text content block sent beside `structuredContent` SHALL be the text the SDK produces today. In that text, every character of the set `S` (U+007F–U+009F, U+2028, U+2029, U+D800–U+DFFF) SHALL be written as `\u` followed by four lowercase hex digits.

- `json.loads(text)` SHALL equal `structuredContent`.
- `structuredContent`, the tool's published output schema, its `tools/list` entry, the `(content, structured)` pair a direct `call_tool` returns, and the SDK's output-model validation SHALL NOT change.
- The conversion SHALL happen after the tool body and the tool decorator have completed. Usage classification therefore sees the same result object as before.
- For every usage row whose size is measured from the tool's result (`_response_size`), the logged `response_size` SHALL equal the length of the text the client receives. Coalesced pre-body refusal rows (`rate_limited` and enforced `slot_timeout`) keep their existing contract: the coalescing template records `response_size` 0, which is unchanged.
- When no field contains a character of `S`, the text block SHALL be byte-identical to its form before this change.

**Excluded.** String-returning tools, whose output FastMCP wraps as `{"result": …}` beside plain prose (31 today), and `read_file`, which returns content blocks. Their text and structured content SHALL be unchanged.

**Independence.** The conversion SHALL be installed whatever the value of `MCP_REJECT_UNKNOWN_ARGUMENTS`.

#### Scenario: A filename-derived title cannot forge a line in the text block

- **WHEN** `read_note` reads, through an MCP client session, a note with no frontmatter title named `a` + U+0085 + `- forged` + U+0085 + `b.md`
- **THEN** the text block SHALL contain `\u0085` and no raw U+0085, and no line of it under `str.splitlines()` SHALL be `- forged`
- **AND** `json.loads(text)` SHALL equal `structuredContent`, whose `title` and `path` hold the original characters

#### Scenario: Content holding a line separator keeps its value

- **WHEN** `read_note` returns a note whose body holds U+2028 and U+2029
- **THEN** the text block SHALL spell them `\u2028` and `\u2029`, and `structuredContent.content` and `json.loads(text)["content"]` SHALL both hold the raw characters

#### Scenario: A not-found refusal keeps its path, prose and code-only sentinel

- **WHEN** `read_note` is called through an MCP client session for the missing path `missing` + U+2029 + `x.md`
- **THEN** the text block SHALL contain `\u2029` and no raw U+2029
- **AND** the decoded `path` and `error` SHALL equal `structuredContent`'s exactly, including the raw U+2029 in the error prose
- **AND** the error's last line SHALL be `MCP-REFUSAL {"code":"not_found"}`, unchanged
- **AND** the call's usage row SHALL be classified as before this change

#### Scenario: Logged size matches what the client receives

- **WHEN** `read_note` returns a note whose body holds two U+2028 characters, and the call's usage row is measured from its result
- **THEN** the usage row's `response_size` SHALL equal the length of the text block the client received

#### Scenario: A coalesced rate refusal keeps its size contract

- **WHEN** a `read_note` call is refused `rate_limited` before its body runs and recorded through the coalescing template
- **THEN** its usage row SHALL record `response_size` 0, as before this change

#### Scenario: An ordinary read is byte-identical

- **WHEN** `read_note` returns a result in which no field contains a character of `S`, including non-ASCII text, emoji and CRLF-normalised content
- **THEN** the text block SHALL be byte-identical to `pydantic_core.to_json(result, fallback=str, indent=2)`, as before this change

#### Scenario: A string tool is untouched

- **WHEN** `list_files` lists, through an MCP client session, a directory named `a` + U+2028 + `b`
- **THEN** its text block SHALL hold the raw U+2028 exactly as before this change, and its `structuredContent.result` SHALL equal that text

#### Scenario: The hook is installed and invoked

- **WHEN** the separator scenario above runs through a real MCP client session, with `MCP_REJECT_UNKNOWN_ARGUMENTS` either true or false
- **THEN** an instrument on the installed conversion SHALL record that it ran for `read_note`, in addition to the exact escaped spelling, decode equality and ordinary-byte identity
- **AND** a direct `mcp.call_tool("read_note", …)` SHALL still return the `(content blocks, structured dict)` pair

#### Scenario: The published surface does not move

- **WHEN** `tools/list` is requested with an API key and with a read-only OAuth grant
- **THEN** the API-key response SHALL equal `tests/fixtures/tools_list_full_v3.json`
- **AND** the read-only grant's ordered tool names SHALL equal `tests/fixtures/tools_list_readonly_oauth.json`, and each of its entries SHALL equal the same-named entry of `tools_list_full_v3.json`, as `tests/test_issue_358_scoped_tools_list.py` already checks
