"""The publish step shared by the tools that write one note or file.

`create_note`, `edit_note`, `set_frontmatter`, `write_file`, the task tools and
`move_task` (its destination) all end the same way: confirm the assignment,
publish, and turn a failure into an answer. The table below pins that answer,
text and code, for each caller and each failure no other test injects there,
and that a failed publication leaves the note as it was, records no event and
refreshes nothing.

The callers differ on purpose:
- `create_note` and `write_file` answer an existing file in their own words;
- `create_note` lets a `RuntimeError` that is not a conflict through;
- `move_task` calls an I/O error of the destination write uncertain;
- the task tools and `move_task` retry a conflict, and say how often.

The last part pins what is recorded after a publication, where no other test
does.
"""
from __future__ import annotations

import errno

import pytest

import src.mcp_server.tools as tools
from src.services import vault_fs
from src.services.vault import (
    UnconfirmedPublication,
    VaultAnchorUnavailable,
    VaultConfirmationUnavailable,
    content_hash_for_bytes,
)
from tests.test_task_tools_e2e import (  # noqa: F401 - `world` is a fixture
    code_of,
    key_of,
    payload_of,
    run,
    world,
)

NOTE, OTHER = b"- [ ] a\n", b"- [ ] other\n"
A = key_of("- [ ] a")
CONFLICT = "File changed while editing: T.md"

# Every caller publishes T.md. `create_note` starts without it.
CALLERS = {
    "create_note": lambda h=None: tools.create_note_impl("T.md", "- [ ] a\n"),
    "edit_note": lambda h=None: tools.edit_note_impl("T.md", "more", append=True, expected_hash=h),
    "set_frontmatter": lambda h=None: tools.set_frontmatter_impl("T.md", {"k": 1}, expected_hash=h),
    "write_file": lambda h=None: tools.write_file_impl(
        "T.md", "new\n", encoding="text", overwrite=True, expected_hash=h),
    "complete_task": lambda h=None: tools.complete_task_impl("T.md", A, expected_hash=h),
    "update_task": lambda h=None: tools.update_task_impl("T.md", A, due="2026-11-12", expected_hash=h),
    "add_task": lambda h=None: tools.add_task_impl("T.md", "b", expected_hash=h),
    "move_task": lambda h=None: tools.move_task_impl(
        "O.md", key_of("- [ ] other"), "T.md", to_expected_hash=h),
}
TASK_TOOLS = ["complete_task", "update_task", "add_task"]

IO = "Failed to write T.md: {e}"
FAILURES = {
    "ValueError": (ValueError("bad value"), "validation_failed", "{e}"),
    "RuntimeError": (RuntimeError("not a conflict"), "validation_failed", "{e}"),
    "VaultFSError": (vault_fs.UnsafePath("unsafe"), "validation_failed", "{e}"),
    "OSError": (OSError(errno.EIO, "I/O error"), "io_failure", IO),
    "PermissionsNotApplied": (
        vault_fs.PermissionsNotApplied("write the access ACL", errno.EIO), "io_failure", IO),
    "FileExistsError": (FileExistsError(errno.EEXIST, "File exists"), "io_failure", IO),
    # Not mapped by any tool: the call fails.
    "UnconfirmedPublication": (UnconfirmedPublication("unconfirmed"), None, None),
    "VaultConfirmationUnavailable": (VaultConfirmationUnavailable("db down"), None, None),
    # Answered by `_confirmed_publication`.
    "VaultAnchorUnavailable": (
        VaultAnchorUnavailable("anchor gone"), "vault_anchor_lost_at_publish", "{e}"),
}
OWN_ANSWER = {
    ("create_note", "RuntimeError"): (None, None),
    ("create_note", "FileExistsError"): (
        "already_exists", "Note already exists: T.md. Use edit_note to modify it."),
    ("write_file", "FileExistsError"): (
        "already_exists", "File already exists: T.md. Pass overwrite=True to replace it."),
    ("move_task", "PermissionsNotApplied"): (
        "io_failure", "Failed to write T.md: {e}. Neither note was changed."),
    ("move_task", "FileExistsError"): ("publication_uncertain", None),
}
ELSEWHERE = {
    ("move_task", f) for f in ("ValueError", "RuntimeError", "OSError")
}  # test_note_write_read_step.py and test_task_move_e2e.py


def prose_of(out) -> str:
    return str(out).rsplit("\nMCP-REFUSAL ", 1)[0].rstrip("\n")


def seed(world, caller):  # noqa: F811
    (world.root / "O.md").write_bytes(OTHER)
    if caller != "create_note":
        (world.root / "T.md").write_bytes(NOTE)


def assert_unchanged(world, caller):  # noqa: F811
    note = world.root / "T.md"
    assert not note.exists() if caller == "create_note" else note.read_bytes() == NOTE
    assert (world.root / "O.md").read_bytes() == OTHER
    assert world.events == []


def fail_every_publication(monkeypatch, exc):
    """The writers raise `exc`; a failed confirmation raises before them."""
    calls = []

    def write(*a, **kw):
        calls.append(1)
        raise exc

    async def confirm(uid, publish):
        calls.append(1)
        raise exc

    if isinstance(exc, (VaultAnchorUnavailable, VaultConfirmationUnavailable)):
        monkeypatch.setattr(tools, "confirmed_publication", confirm)
    else:
        monkeypatch.setattr(tools, "write_file_at", write)
        monkeypatch.setattr(tools, "write_bytes_at", write)
    return calls


@pytest.mark.parametrize("caller,failure", [
    (c, f) for c in CALLERS for f in FAILURES if (c, f) not in ELSEWHERE])
def test_a_failed_publication(world, monkeypatch, caller, failure):  # noqa: F811
    exc, code, text = FAILURES[failure]
    code, text = OWN_ANSWER.get((caller, failure), (code, text))
    seed(world, caller)
    calls = fail_every_publication(monkeypatch, exc)

    if code is None:
        with pytest.raises(type(exc)) as caught:
            run(CALLERS[caller]())
        assert caught.value is exc
        assert world.usage[0]["error"] == tools._TOOL_EXCEPTION_MARKER
    else:
        out = run(CALLERS[caller]())
        assert code_of(out) == code, out
        assert text is None or prose_of(out) == text.format(e=exc)
        assert out.disposition == ("partial" if code == "publication_uncertain" else "refused")
    assert calls == [1]  # never retried
    assert_unchanged(world, caller)


@pytest.mark.parametrize("sent", [False, True], ids=["no_hash", "with_hash"])
@pytest.mark.parametrize("caller", list(CALLERS))
def test_a_conflict_at_every_attempt(world, monkeypatch, caller, sent):  # noqa: F811
    seed(world, caller)
    calls = fail_every_publication(monkeypatch, RuntimeError(CONFLICT))
    out = run(CALLERS[caller](content_hash_for_bytes(NOTE) if sent else None))

    text, attempts, recorded = CONFLICT, 1, None
    if not sent and caller in TASK_TOOLS:
        text += (" — 3 attempts, each re-reading the note and re-resolving the task, met a "
                 "concurrent change. Nothing was written; call again.")
        attempts, recorded = 3, 3
    elif not sent and caller == "move_task":
        text += (" — 3 attempts, each re-reading both notes, met a concurrent change to the "
                 "destination. Nothing was written; call again.")
        attempts, recorded = 3, "3/0"
    assert prose_of(out) == text
    assert payload_of(out) == {"code": "concurrent_write", "path": "T.md", "nothing_written": True}
    assert len(calls) == attempts
    assert world.usage[0].get("task_write_attempts") == recorded
    assert_unchanged(world, caller)


@pytest.mark.parametrize("caller", TASK_TOOLS)
def test_a_failure_after_a_conflict_is_answered_as_that_failure(world, monkeypatch, caller):  # noqa: F811
    seed(world, caller)
    failures = [RuntimeError(CONFLICT), OSError(errno.EIO, "I/O error")]

    def write(*a, **kw):
        raise failures.pop(0)

    monkeypatch.setattr(tools, "write_file_at", write)
    out = run(CALLERS[caller]())
    assert (code_of(out), prose_of(out)) == ("io_failure", "Failed to write T.md: [Errno 5] I/O error")
    assert failures == [] and "task_write_attempts" not in world.usage[0]
    assert_unchanged(world, caller)


# ── what is recorded after a publication ────────────────────────────────────


def test_an_edit_to_the_same_bytes_publishes_and_records_nothing(world, monkeypatch):  # noqa: F811
    seed(world, "edit_note")
    published = []
    real = tools.write_file_at
    monkeypatch.setattr(tools, "write_file_at",
                        lambda t, c, **kw: published.append(c) or real(t, c, **kw))
    out = run(tools.edit_note_impl("T.md", NOTE.decode(), replace_frontmatter=True))
    assert code_of(out) is None and out.endswith(f"content_hash: {content_hash_for_bytes(NOTE)}")
    assert published == [NOTE.decode()] and world.events == []


def test_a_guarded_overwrite_with_the_same_bytes_still_records_the_event(world):  # noqa: F811
    """Unlike `edit_note`: only the refresh is skipped."""
    seed(world, "write_file")
    run(tools.write_file_impl("T.md", NOTE.decode(), encoding="text", overwrite=True,
                              expected_hash=content_hash_for_bytes(NOTE)))
    assert [(e[0], e[1][0][:2]) for e in world.events] == [("event", ("modified", "T.md"))]


def test_a_file_that_is_not_a_note_records_nothing(world):  # noqa: F811
    out = run(tools.write_file_impl("T.txt", "- [ ] a\n", encoding="text"))
    assert code_of(out) is None and (world.root / "T.txt").read_bytes() == NOTE
    assert world.events == []


def test_a_created_note_records_one_created_event(world):  # noqa: F811
    run(CALLERS["create_note"]())
    assert [(e[0], e[1][0][:2]) for e in world.events] == [("event", ("created", "T.md"))]
