"""The owner rule: which rows a caller may see or change.

One definition for the tools, the index pass and the panel; `None` is the
NULL-owned slice, never "every row" (docs/architecture/
vault-roots-and-tenancy.md, "The read path's owner predicate is total").
"""


def _owner_predicate_for(entity, uid: int | None):
    """The ownership predicate for one entity or alias with a `user_id`.

    Takes the entity so a graph query can carry the predicate in a JOIN's ON
    clause — for an outer join that is the difference between "this edge
    resolves to nothing I own" and "drop the row entirely", and dangling links
    must still be reported (#127, D1).
    """
    return entity.user_id.is_(None) if uid is None else entity.user_id == uid


def _note_owner_predicate(uid: int | None):
    """Return the exact NoteMetadata ownership predicate for a vault context.

    Total over `uid`: `None` is `IS NULL`, never "no predicate". Read paths use
    the same mapping as the write paths — see `apply_note_filters`.
    """
    from src.models.db import NoteMetadata

    return _owner_predicate_for(NoteMetadata, uid)
