"""The owner clause of the statements built outside `tools.py`, as SQL.

`None` owns the NULL slice and a user owns exactly their own rows; a missing
or widened clause reads or deletes another tenant's notes. Each case compiles
the real statement and compares every mention of the owner column.
"""

import datetime
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from src.control_panel import empty_vault_confirm
from src.models.db import NoteMetadata, NoteTask
from src.services import (
    embeddings,
    empty_prune,
    filters,
    indexer,
    task_query,
    task_settings,
    task_write,
)
from src.services.transfer import canonical_vault_root
from tests.test_indexer_single_user_scope import _Result, _Session, _sql

UIDS = pytest.mark.parametrize("uid", [None, 7])


def _assert_owned(stmt, uid, table="notes_metadata"):
    """Exactly one owner condition, ANDed into the WHERE or ON, and the right one."""
    where = " ".join(_sql(stmt).split()).split(" FROM " if stmt.is_select else " WHERE ", 1)[1]
    owner = f"{table}.user_id IS NULL" if uid is None else f"{table}.user_id = {uid}"
    assert re.findall(rf"{table}\.user_id (?:IS NULL|\S+ \S+)", where) == [owner]
    assert owner in re.split(" (?:AND|WHERE|ORDER BY) ", where)


class _Scalar(_Result):
    def scalar_one(self):
        return 0

    def one(self):
        return 0, 0

    def scalars(self):
        return self


@UIDS
def test_pure_statements(uid):
    stmt = select(NoteMetadata.id)
    _assert_owned(filters.apply_note_filters(stmt, user_id=uid), uid)
    _assert_owned(filters.apply_note_filters(stmt, folder="a/", tags=["t"], user_id=uid), uid)
    for with_id in (False, True):
        _assert_owned(indexer._owner_scoped_rows_stmt(uid, with_id=with_id), uid)
    settings_stmt = select(task_settings.TaskSettings.id).where(task_settings._owner_predicate(uid))
    _assert_owned(settings_stmt, uid, "task_settings")


@UIDS
@pytest.mark.asyncio
async def test_counts(uid):
    session = _Session([_Scalar(), _Scalar()])
    await embeddings.rechunk_pending_count(session, uid)
    await empty_vault_confirm.indexed_note_count(session, uid)
    assert len(session.statements) == 2
    for stmt in session.statements:
        _assert_owned(stmt, uid)


@UIDS
@pytest.mark.asyncio
async def test_task_queries(uid):
    _assert_owned(select(NoteTask.line).where(task_query._join_on(uid)), uid)
    session = _Session([_Scalar() for _ in range(5)])
    await task_query._resolve_hashed(session, uid, {"h": "0" * 32})
    await task_query._note_counts(session, uid, folder=None, path=None)
    await task_write.duplicate_scan(session, uid, task_settings.defaults(), "buy milk", ["milk"])
    assert len(session.statements) == 5
    for stmt in session.statements:
        _assert_owned(stmt, uid)


@UIDS
@pytest.mark.asyncio
async def test_index_pass_derivations(tmp_path, uid):
    session = _Session()
    await indexer._update_links_for_changed(session, tmp_path, [], user_id=uid)
    links = len(session.statements)
    await indexer._update_tasks_for_changed(
        session, ["a.md"], user_id=uid, paths_to_id=None, bodies={}, line_offsets={},
        skips=[], skipped_paths=None,
    )
    _assert_owned(session.statements[0], uid)
    _assert_owned(session.statements[links], uid)


@UIDS
@pytest.mark.asyncio
async def test_link_backfill_and_tsvector_rebuild(monkeypatch, tmp_path, uid):
    async def permitted(*_args):
        return True

    session = _Session()
    monkeypatch.setattr(indexer, "async_session", lambda: session)
    monkeypatch.setattr(indexer, "_ancillary_pass_is_permitted", permitted)
    await indexer._link_backfill_pinned(uid, tmp_path, -1)
    await indexer._rebuild_tsvectors_pinned(session, uid, tmp_path, -1, "")
    assert len(session.statements) == 3
    for stmt in session.statements:
        _assert_owned(stmt, uid)


@UIDS
@pytest.mark.asyncio
async def test_index_pass_prune(monkeypatch, tmp_path, uid):
    async def reconcile(*_args):
        return False, None

    async def classify(*_args, **_kwargs):
        return SimpleNamespace(verdict=indexer.PROVENANCE_KEEP), None, None

    async def recheck(*_args):
        return None

    row = SimpleNamespace(
        id=1, file_path="gone.md", content_hash="hash",
        extraction_version=indexer.CURRENT_EXTRACTION_VERSION,
        stat_size=None, stat_mtime_ns=None, stat_ctime_ns=None, stat_ino=None,
        scan_clock=datetime.datetime.now(datetime.timezone.utc),
    )
    session = _Session([_Result([row]), _Result([row])])
    monkeypatch.setattr(indexer, "async_session", lambda: session)
    monkeypatch.setattr(indexer, "_vault_root", lambda _uid: tmp_path)
    monkeypatch.setattr(indexer, "_refuse_quarantined_pass", lambda *_a: None)
    monkeypatch.setattr(indexer, "_reconcile_provenance", reconcile)
    monkeypatch.setattr(indexer, "classify_for_pass", classify)
    monkeypatch.setattr(indexer, "_recheck_empty_prune", recheck)
    empty_prune.grant(uid, canonical_vault_root(tmp_path))
    await indexer.index_vault(user_id=uid)
    prune = [s for s in session.statements if getattr(s, "is_delete", False)]
    assert len(prune) == 1
    _assert_owned(prune[0], uid)
