## ADDED Requirements

### Requirement: A structured tool result's text block SHALL be line-safe JSON equal in value to its structured content

For every tool with a structured return type (today, `read_note`), the text content block sent beside `structuredContent` SHALL be the text the SDK produces today. In that text, every character of the set `S` (U+007F–U+009F, U+2028, U+2029, U+D800–U+DFFF) SHALL be written as `\u` followed by four lowercase hex digits.

- `json.loads(text)` SHALL equal `structuredContent`.
- `structuredContent`, the tool's published output schema and its `tools/list` entry SHALL NOT change.
- The conversion SHALL happen after the tool body and the tool decorator have completed, so usage classification sees the same result object as before.
- When no field contains a character of `S`, the text block SHALL be byte-identical to its form before this change.

#### Scenario: A filename-derived title cannot forge a line in the text block

- **WHEN** `read_note` reads, through an MCP client session, a note with no frontmatter title named `a` + U+0085 + `- forged` + U+0085 + `b.md`
- **THEN** the text block SHALL contain no raw U+0085, and no line of it under `str.splitlines()` SHALL be `- forged`
- **AND** `json.loads(text)` SHALL equal `structuredContent`, whose `title` and `path` hold the original characters

#### Scenario: Content holding a line separator keeps its value

- **WHEN** `read_note` returns a note whose body holds U+2028 and U+2029
- **THEN** the text block SHALL spell them `\u2028` and `\u2029`, and `structuredContent.content` and `json.loads(text)["content"]` SHALL both hold the raw characters

#### Scenario: A refusal in the error field stays intact

- **WHEN** `read_note` is refused with a message whose sentinel carries a path holding U+2029
- **THEN** the text block SHALL decode to the same `error` string as `structuredContent.error`, and that string's last line SHALL be the sentinel

#### Scenario: An ordinary read is byte-identical

- **WHEN** `read_note` returns a result in which no field contains a character of `S`, including non-ASCII text, emoji and CRLF-normalised content
- **THEN** the text block SHALL be byte-identical to the text produced before this change

#### Scenario: The published surface does not move

- **WHEN** `tools/list` is requested with an API key and with a read-only OAuth grant
- **THEN** the responses SHALL equal `tests/fixtures/tools_list_full_v3.json` and `tests/fixtures/tools_list_readonly_oauth.json` without regeneration

#### Scenario: An SDK path that skips the seam is caught

- **WHEN** the structured-result conversion no longer passes through the seam (for example after an SDK upgrade)
- **THEN** the end-to-end separator scenario above SHALL fail
