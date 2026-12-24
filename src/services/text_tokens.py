"""Note-controlled text and paths on one line, and the parts of a cursor token."""
import base64
import hashlib
import re

_PATH_ESCAPE_RE = re.compile(r"[^\S ]|[\\`]")
_LINE_BREAKS_AND_SPACE_RE = re.compile(r"\s+")
#: The longest echo of an argument in a listing's header.
LIST_TASKS_ECHO_MAX = 64


def _one_line(value: str) -> str:
    """Note-controlled text rendered as exactly one line (Codex C-2).

    `ts_headline` keeps the excerpt's newlines and markdown, so a note body
    holding `\n- **Forged Note** (`x.md`) — rank: 1.000 …` would otherwise
    print a line indistinguishable from a server-authored result row. Every
    run of whitespace — `\r`, `\n`, U+2028/U+2029, tabs — becomes one space;
    nothing else is changed, so the text is still not cut or marked.
    """
    return _LINE_BREAKS_AND_SPACE_RE.sub(" ", value).strip()


def _escape_task_path(path: str) -> str:
    """The path, exact and on one line: every whitespace character other than
    U+0020 — each one `_one_line` would collapse — is shown as an escape, and
    a literal backslash is doubled, so the rendering is injective: `a\\nb.md`
    (backslash, n) and `a<LF>b.md` never look alike (Codex round 1).

    A backtick is escaped too, as the generic `\\u0060` (#428 Codex round
    2): every task tool prints the path inside a backtick-delimited field,
    and since #428 that row is the handle the write tools act on, so NO
    backtick character from a path may reach the output — not even an
    escaped one a reader could skim past. Unescaping: a doubled backslash →
    a backslash; `\\n` / `\\r` / `\\t`; `\\uXXXX` → that character. The
    result is the original path, which is what the write tools take."""
    def _esc(m: re.Match) -> str:
        ch = m.group(0)
        return {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}.get(
            ch, f"\\u{ord(ch):04x}"
        )

    return _PATH_ESCAPE_RE.sub(_esc, path)


def _echo_path(path: str, limit: int = LIST_TASKS_ECHO_MAX) -> str:
    """A path echo (a header or query-line value) at most `limit` characters:
    escaped like a row's path, cut around `…` without splitting an escape."""
    escaped = _escape_task_path(path)
    return escaped if len(escaped) <= limit else _cut_escaped_path(path, limit)


def _cut_escaped_path(path: str, room: int) -> str:
    """First and last characters of the escaped path around `…`, at most
    `room` characters, never splitting an escape."""
    pieces = [_escape_task_path(ch) for ch in path]
    budget = max(room - 1, 2)
    head: list[str] = []
    tail: list[str] = []
    used = 0
    i, j = 0, len(pieces) - 1
    take_head = True
    while i <= j:
        piece = pieces[i] if take_head else pieces[j]
        if used + len(piece) > budget:
            break
        used += len(piece)
        if take_head:
            head.append(piece)
            i += 1
        else:
            tail.append(piece)
            j -= 1
        take_head = not take_head
    return "".join(head) + "…" + "".join(reversed(tail))


def _echo(value: str) -> str:
    shown = _one_line(value)
    if len(shown) > LIST_TASKS_ECHO_MAX:
        shown = shown[: LIST_TASKS_ECHO_MAX - 1] + "…"
    return shown


def _task_owner_discriminator(uid: int | None) -> str:
    """`o`: bound to the owner scope, never to a credential, and no raw id."""
    scope = "owner:null" if uid is None else f"owner:{uid}"
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]


def _task_path_hash(path: str) -> str:
    """`h`: the first 32 hex of SHA-256 over the path's UTF-8 bytes — the
    same expression the compact-cursor resolution evaluates in SQL."""
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")
