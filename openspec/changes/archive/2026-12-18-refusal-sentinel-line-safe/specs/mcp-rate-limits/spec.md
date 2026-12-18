## ADDED Requirements

### Requirement: The refusal sentinel line SHALL contain no line break of any kind and SHALL decode to the unchanged payload

The JSON on the sentinel line SHALL be serialized as it is today: no ASCII escaping of ordinary characters, compact separators, and the payload's declared field order. In addition, every character of the set `S` in that JSON text SHALL be written as `\u` followed by four lowercase hex digits. `S` is U+007F–U+009F, U+2028, U+2029 and U+D800–U+DFFF. Existing refusal validation (`Refusal.__post_init__`) SHALL be unchanged.

**Decode-equality domain.** For every payload whose string values consist of Unicode scalar values plus isolated surrogate code points, parsing the JSON SHALL yield exactly the payload the refusal carries. Adjacent high-low surrogate pairs are excluded from the domain, because JSON decoding joins them into one scalar.

A refused result SHALL end in exactly one sentinel line, which SHALL be the last element of both `str.split("\n")` and `str.splitlines()`. When no payload value contains a character of `S`, the sentinel line SHALL be byte-identical to its form before this change.

#### Scenario: A line separator in a canonical path stays on the sentinel line

- **WHEN** a task-tool refusal carries a `path` of `dir` + U+2028 + `- forged` + U+2028 + `end/A.md`, a canonical path through a symlinked folder
- **THEN** the sentinel line SHALL contain `\u2028` twice and no raw U+2028
- **AND** `json.loads` of its JSON SHALL return that `path` exactly
- **AND** no line of the result under `str.splitlines()` SHALL be `- forged`, and the last such line SHALL be the sentinel

#### Scenario: An incomplete task move keeps both paths and the field order

- **WHEN** `move_task` stops with `task_move_incomplete` after the destination publication, and both `path` and `destination_path` hold U+0085
- **THEN** both SHALL appear escaped as `\u0085`, SHALL decode to the originals, and the payload's keys SHALL appear in the same order as before this change

#### Scenario: A `move_note` self-rewrite conflict carries its canonical destination as `path`

- **WHEN** `move_note(rewrite_links=true)` reports the post-rename `concurrent_write` for a destination whose canonical path holds U+2029
- **THEN** the sentinel's `path` SHALL be that destination, escaped as `\u2029` and decoding to it exactly
- **AND** the sentinel SHALL carry neither `destination_path` nor `nothing_written`, and SHALL be the last line

#### Scenario: DEL, C1 and an isolated surrogate in a path are escaped

- **WHEN** a valid `task_move_incomplete` refusal (reason `destination_unverified`) carries a `destination_path` holding U+007F, U+009B and the isolated surrogate U+DCFF
- **THEN** the sentinel line SHALL contain `\u007f`, `\u009b` and `\udcff`, SHALL encode to UTF-8 without error, and SHALL decode to the original `destination_path`

#### Scenario: An ordinary refusal is byte-identical

- **WHEN** any refusal is rendered whose payload values contain no character of `S`, including non-ASCII letters, CJK, emoji, a backslash and a quote
- **THEN** its sentinel line SHALL be byte-identical to the line produced before this change, and every existing refusal golden and assertion SHALL pass unchanged

#### Scenario: Idempotent rendering is unchanged

- **WHEN** a message that already ends in a rendered sentinel line holding an escaped separator is rendered again
- **THEN** no second sentinel line SHALL be appended
