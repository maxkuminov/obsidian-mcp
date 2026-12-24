"""The read step shared by every tool that rewrites an existing note.

`edit_note`, `set_frontmatter`, the task tools and `move_task` (for each of its
two notes) start a write the same way: read the note under the size cap,
answer an over-cap or unreadable file, check `expected_hash`, decode. The
tables below pin the exact text and code of every refusal of that step, for
each caller, with required-hash mode off and on, and that a refusal writes
nothing.

The one difference between the callers is required-hash mode: `edit_note` and
`set_frontmatter` obey `WRITE_PRECONDITION_REQUIRED`; the task tools and
`move_task` do not, because their path and task id satisfy it (`add_task` is
exempt).

The last part pins the refresh and event order of the task tools, and the
partial failures of `move_task`, where no other test does.
"""
from __future__ import annotations

import errno

import pytest

import src.mcp_server.tools as tools
from src.services.vault import (
    VaultAnchorUnavailable,
    VaultAssignmentChanged,
    VaultConfirmationUnavailable,
    content_hash_for_bytes,
)
from tests.test_task_move_e2e import (
    INBOX,
    MONEY,
    MOVED_MONEY,
    TASK,
    confirm_hook,
    line_of,
    order,
    setup_pair,
    source_hook,
    write_hook,
)
from tests.test_task_tools_e2e import (  # noqa: F401 - `world` is a fixture
    code_of,
    key_of,
    payload_of,
    read,
    run,
    world,
    write,
)

STALE = "sha256:" + "0" * 64
CAP = 100
OTHER = b"- [ ] other\n"
A, O = key_of("- [ ] a"), key_of("- [ ] other")

# The note under test is always T.md; `move_task` also gets O.md.
CALLERS = {
    "edit_note": lambda h: tools.edit_note_impl("T.md", "more", append=True, expected_hash=h),
    "set_frontmatter": lambda h: tools.set_frontmatter_impl("T.md", {"k": 1}, expected_hash=h),
    "complete_task": lambda h: tools.complete_task_impl("T.md", A, expected_hash=h),
    "update_task": lambda h: tools.update_task_impl("T.md", A, due="2026-11-12", expected_hash=h),
    "add_task": lambda h: tools.add_task_impl("T.md", "b", expected_hash=h),
    "move_task source": lambda h: tools.move_task_impl("T.md", A, "O.md", expected_hash=h),
    "move_task destination": lambda h: tools.move_task_impl("O.md", O, "T.md", to_expected_hash=h),
}
OBEYS_REQUIRED_MODE = {"edit_note", "set_frontmatter"}

NOTES = {
    "normal": b"- [ ] a\n",
    "over_cap": b"- [ ] a\n" + b"x" * 200,
    "not_utf8": b"- [ ] a\n\xff\n",
    "unreadable": b"- [ ] a\n",
}
READ_FAILURES = {
    "over_cap": ("size_limit", "Failed to read T.md: File too large: T.md is 208 bytes (max 100)"),
    "not_utf8": ("io_failure", "Failed to read T.md: 'utf-8' codec can't decode byte 0xff in "
                               "position 8: invalid start byte"),
    "unreadable": ("io_failure", "Failed to read T.md: [Errno 13] Permission denied"),
}
PRECONDITION_TEXT = {
    "precondition_required": (
        "{tool}: this deployment requires every write to name the bytes it is replacing "
        "(WRITE_PRECONDITION_REQUIRED). Resend with expected_hash. Nothing was written. T.md "
        "currently hashes to {current}, which you may send as expected_hash if nothing changes in "
        "between."),
    "stale_precondition": (
        "{tool}: T.md has changed since the hash you supplied was taken, so this write was "
        "refused rather than applied to bytes you have not seen. Nothing was written. Its current "
        "content_hash is {current} — re-read the file, recompute the write from its current bytes, "
        "and resend; the hash named here may be sent as expected_hash if nothing else changes in "
        "between. `read_note` returns a note's hash as `content_hash`; `read_file(hash_only=true)` "
        "returns a raw file's."),
    "precondition_unavailable": (
        "{tool}: T.md is larger than MAX_NOTE_BYTES (100 bytes), the most this tool may read, so "
        "its current bytes cannot be hashed and no precondition can be checked. Nothing was "
        "written. Raising MAX_NOTE_BYTES is an operator action; to fetch this file's bytes, use "
        "the transfer download route (`request_download`)."),
}


def expected_code(caller: str, required: bool, sent: str, note: str) -> str | None:
    """The refusal code, or None when the write goes through."""
    enforced = required and caller in OBEYS_REQUIRED_MODE
    if note == "unreadable":
        return "io_failure"
    if note == "over_cap":
        return "size_limit" if sent == "none" and not enforced else "precondition_unavailable"
    if sent == "stale":
        return "stale_precondition"
    if sent == "none" and enforced:
        return "precondition_required"
    return "io_failure" if note == "not_utf8" else None


@pytest.mark.parametrize("note", list(NOTES))
@pytest.mark.parametrize("sent", ["none", "matching", "stale"])
@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
@pytest.mark.parametrize("caller", list(CALLERS))
def test_the_read_step(world, monkeypatch, caller, required, sent, note):  # noqa: F811
    monkeypatch.setattr(tools.settings, "write_precondition_required", required)
    monkeypatch.setattr(tools, "MAX_NOTE_BYTES", CAP)
    target, other = world.root / "T.md", world.root / "O.md"
    target.write_bytes(NOTES[note])
    other.write_bytes(OTHER)
    if note == "unreadable":
        real_read = tools.read_bytes_at

        def denied(t, *a, **kw):
            if t.rel == "T.md":
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_read(t, *a, **kw)

        monkeypatch.setattr(tools, "read_bytes_at", denied)
    current = content_hash_for_bytes(NOTES[note])

    out = run(CALLERS[caller]({"none": None, "matching": current, "stale": STALE}[sent]))

    code = expected_code(caller, required, sent, note)
    assert code_of(out) == code, out
    if code is None:
        assert target.read_bytes() != NOTES[note]
        return
    assert target.read_bytes() == NOTES[note] and other.read_bytes() == OTHER
    assert world.events == []
    assert out.disposition == "refused"
    prose = str(out).rsplit("\nMCP-REFUSAL ", 1)[0].rstrip("\n")
    if code in PRECONDITION_TEXT:
        text = PRECONDITION_TEXT[code].format(tool=caller.split()[0], current=current)
        assert prose == text
        payload = {"code": code, "path": "T.md", "nothing_written": True}
        if code == "precondition_unavailable":
            payload |= {"cap_name": "MAX_NOTE_BYTES", "cap_bytes": CAP}
        else:
            payload |= {"current_hash": current}
        assert payload_of(out) == payload
    else:
        assert (code, prose) == READ_FAILURES[note]


def test_move_task_answers_for_the_source_before_reading_the_destination(world, monkeypatch):  # noqa: F811
    key = setup_pair(world)
    reads = []
    real_read = tools.read_bytes_at
    monkeypatch.setattr(tools, "read_bytes_at",
                        lambda t, *a, **kw: reads.append(t.rel) or real_read(t, *a, **kw))
    out = run(tools.move_task_impl("Inbox.md", key, "Projects/Money.md",
                                   expected_hash=STALE, to_expected_hash=STALE))
    assert code_of(out) == "stale_precondition" and payload_of(out)["path"] == "Inbox.md"
    assert reads == ["Inbox.md"]


@pytest.mark.parametrize("caller,args", [
    ("complete_task", ("Inbox.md", key_of(TASK))),
    ("move_task", ("Projects/Money.md", key_of("- [ ] Pay rent"), "Inbox.md")),
])
def test_a_retry_that_reads_an_undecodable_note_is_a_read_failure(world, monkeypatch, caller, args):  # noqa: F811
    """The step runs again on every retry after an in-call conflict."""
    setup_pair(world)
    broken = b"\xff another writer\n"
    calls = write_hook(monkeypatch, lambda n, t: (world.root / "Inbox.md").write_bytes(broken))
    out = run(getattr(tools, f"{caller}_impl")(*args))
    assert calls == ["Inbox.md"]
    assert code_of(out) == "io_failure"
    assert out.startswith("Failed to read Inbox.md: 'utf-8' codec can't decode byte 0xff in position 0")
    assert (world.root / "Inbox.md").read_bytes() == broken
    assert read(world, "Projects/Money.md") == MONEY and world.events == []


# ── refresh before event, for the task tools without such a test ────────────


@pytest.mark.parametrize("caller", ["update_task", "add_task"])
def test_the_task_tools_refresh_before_the_event(world, caller):  # noqa: F811
    write(world, "T.md", "- [ ] a\n")
    out = run(CALLERS[caller](None))
    assert code_of(out) is None, out
    published = (world.root / "T.md").read_bytes()
    assert order(world) == [("refresh", "T.md"), ("event", "T.md")]
    assert world.events[0][2] == published
    assert world.events[1][1][0][0] == "modified"


# ── move_task: the ways to a partial outcome no other test takes ────────────


def assert_stopped_after_the_destination(world, out, reason):  # noqa: F811
    p = payload_of(out)
    assert (p["code"], p["reason"]) == ("task_move_incomplete", reason), out
    assert out.disposition == "partial" and "nothing_written" not in p
    assert read(world, "Projects/Money.md") == MOVED_MONEY
    # The destination was refreshed and recorded; the source was neither.
    assert order(world) == [("refresh", "Projects/Money.md"), ("event", "Projects/Money.md")]


def test_a_source_that_keeps_changing_is_partial_after_three_attempts(world, monkeypatch):  # noqa: F811
    key = setup_pair(world)
    calls = source_hook(monkeypatch, world,
                        lambda p: p.write_bytes(p.read_bytes() + b"another writer\n"), times=3)
    out = run(tools.move_task_impl("Inbox.md", key, "Projects/Money.md"))
    assert_stopped_after_the_destination(world, out, "concurrent_write")
    assert calls == ["Projects/Money.md"] + ["Inbox.md"] * 3
    assert read(world, "Inbox.md") == INBOX + "another writer\n" * 3
    assert world.usage[0]["task_write_attempts"] == "1/3"


@pytest.mark.parametrize("edit,reason", [
    (lambda p: p.write_bytes(b"\xff another writer\n"), "concurrent_write"),
    (lambda p: p.write_bytes(b"x" * 5000), "concurrent_write"),
    (lambda p: p.unlink(), "source_missing"),
], ids=["not_utf8", "over_cap", "deleted"])
def test_a_conflicting_source_that_cannot_be_read_again(world, monkeypatch, edit, reason):  # noqa: F811
    monkeypatch.setattr(tools, "MAX_NOTE_BYTES", 1000)
    key = setup_pair(world)
    calls = source_hook(monkeypatch, world, edit)
    out = run(tools.move_task_impl("Inbox.md", key, "Projects/Money.md"))
    assert_stopped_after_the_destination(world, out, reason)
    assert calls == ["Projects/Money.md", "Inbox.md"]  # no second attempt


@pytest.mark.parametrize("exc", [ValueError("not a conflict"), RuntimeError("not a conflict")])
def test_another_failure_of_the_source_write_is_partial_io_failure(world, monkeypatch, exc):  # noqa: F811
    key = setup_pair(world)

    def fail(n, t):
        if t.rel == "Inbox.md":
            raise exc

    calls = write_hook(monkeypatch, fail)
    out = run(tools.move_task_impl("Inbox.md", key, "Projects/Money.md"))
    assert_stopped_after_the_destination(world, out, "io_failure")
    assert calls == ["Projects/Money.md", "Inbox.md"]
    assert read(world, "Inbox.md") == INBOX


@pytest.mark.parametrize("exc", [ValueError("not a conflict"), RuntimeError("not a conflict")])
def test_another_failure_of_the_destination_write_changes_neither_note(world, monkeypatch, exc):  # noqa: F811
    key = setup_pair(world)

    def fail(n, t):
        raise exc

    calls = write_hook(monkeypatch, fail)
    out = run(tools.move_task_impl("Inbox.md", key, "Projects/Money.md"))
    assert code_of(out) == "validation_failed" and out.startswith("not a conflict")
    assert out.disposition == "refused" and calls == ["Projects/Money.md"]
    assert read(world, "Inbox.md") == INBOX and read(world, "Projects/Money.md") == MONEY
    assert world.events == []


@pytest.mark.parametrize("exc,reason", [
    (VaultAssignmentChanged("changed"), "vault_assignment_changed"),
    (VaultAnchorUnavailable("anchor gone"), "vault_anchor_lost_at_publish"),
    (VaultConfirmationUnavailable("db down"), "vault_confirmation_unavailable"),
])
def test_an_unconfirmed_source_write_keeps_the_destination_refresh_and_event(world, monkeypatch, exc, reason):  # noqa: F811
    key = setup_pair(world)

    def refuse(n):
        if n == 2:
            raise exc

    confirm_hook(monkeypatch, refuse)
    out = run(tools.move_task_impl("Inbox.md", key, "Projects/Money.md"))
    assert_stopped_after_the_destination(world, out, reason)
    assert read(world, "Inbox.md") == INBOX
    assert line_of(out, "destination:") == (
        f"destination: this call wrote the task at line 3, id {key}; it was not re-checked after that")
