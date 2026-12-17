"""Threads (2.8, mlp.threads): thread_size / thread_first kept up to date by every save and delete of the importer."""
import asyncio
import socket
from datetime import datetime, timedelta, timezone

import pytest

from mlp import settings, core, threads
from mlp import main as mlp_main
from mlp import handoff


def _rethink_up() -> bool:
    try:
        with socket.create_connection((settings.rethink_host, settings.rethink_port), timeout=1):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _rethink_up(), reason='RethinkDB is not reachable')

T0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)


def doc(id_, message_id, seconds, **kw):
    host = id_.split(':')[0]
    d = {'id': id_, 'host': host, 'queue_id': id_.split(':')[-1], 'message_id': message_id,
         'timestamp': T0 + timedelta(seconds=seconds), 'mail_from': 'alice@example.com',
         'status': {'code': 'sent', 'message': ''}, 'lines': [{'message': 'x'}]}
    d.update(kw)
    return d


async def _drop_db():
    from rethinkdb import RethinkDB
    r = RethinkDB()
    r.set_loop_type('asyncio')
    conn = await r.connect(settings.rethink_host, settings.rethink_port)
    try:
        if settings.rethink_db in await r.db_list().run(conn):
            await r.db_drop(settings.rethink_db).run(conn)
    finally:
        await conn.close()


@pytest.fixture
def db(monkeypatch):
    assert settings.rethink_db.startswith('mlp_test'), 'refusing to run against a non-test database'
    monkeypatch.setattr(settings, 'import_batch_size', 2)
    getattr(core, '__STORE').clear()
    core.reset_rethink()
    core.clear_pool()
    asyncio.run(_drop_db())
    yield
    getattr(core, '__STORE').clear()
    core.reset_rethink()
    core.clear_pool()
    asyncio.run(_drop_db())


async def _threads():
    db_, conn, _ = await core.get_rethink()
    await db_.table('sent_mail').index_wait().run(conn)
    rows = await db_.table('sent_mail').pluck('id', 'thread_size', 'thread_first').coerce_to('array').run(conn)
    return {row['id']: (row.get('thread_size'), row.get('thread_first')) for row in rows}


def run(coro):
    async def wrapped():
        try:
            return await coro
        finally:
            await core.close_rethink(discard=True)
    return asyncio.run(wrapped())


def test_save_and_new_source(db):
    async def go():
        # Postfix logs the Message-ID without <>, the proxy and Exchange Online with them (and in other case)
        totals = await mlp_main.save_documents([
            doc('mx08:AA01', 'Thr-1@Example.com', 0),
            doc('relay:k1', '<thr-1@example.com>', 2),
            doc('tenant-a:t1', '<THR-1@example.com>', 5),
            doc('mx08:BB02', '', 1),                    # no Message-ID: its own thread
            doc('mx09:CC03', '<other@example.com>', 3),
        ])
        first = await _threads()
        # the same mail seen by another server, earlier than all others; ties are broken by id
        await mlp_main.save_documents([doc('mx07:DD04', '<thr-1@example.com>', -1),
                                       doc('mx06:EE05', '<other@example.com>', 3)])
        second = await _threads()
        again = await mlp_main.save_documents([doc('mx07:DD04', '<thr-1@example.com>', -1)])
        return totals, first, second, again

    totals, first, second, again = run(go())
    assert totals['inserted'] == 5 and totals['errors'] == 0
    assert first == {'mx08:AA01': (3, True), 'relay:k1': (3, False), 'tenant-a:t1': (3, False),
                     'mx08:BB02': (1, True), 'mx09:CC03': (1, True)}
    assert second['mx07:DD04'] == (4, True) and second['mx08:AA01'] == (4, False)
    assert second['relay:k1'] == second['tenant-a:t1'] == (4, False)
    assert second['mx06:EE05'] == (2, True) and second['mx09:CC03'] == (2, False)    # same time: lower id first
    assert again['unchanged'] == 1                                                   # saved again unchanged


def test_changed_message_id_and_time(db):
    async def go():
        await mlp_main.save_documents([doc('mx08:AA01', '<a@example.com>', 0), doc('mx09:AA02', '<a@example.com>', 1),
                                       doc('mx09:BB01', '<b@example.com>', 5)])
        # mx09:AA02 now has another Message-ID: thread a shrinks, thread b grows; then it moves before b's first
        await mlp_main.save_documents([doc('mx09:AA02', '<b@example.com>', 9)])
        moved = await _threads()
        await mlp_main.save_documents([doc('mx09:AA02', '<b@example.com>', 4)])
        return moved, await _threads()

    moved, earlier = run(go())
    assert moved == {'mx08:AA01': (1, True), 'mx09:AA02': (2, False), 'mx09:BB01': (2, True)}
    assert earlier['mx09:AA02'] == (2, True) and earlier['mx09:BB01'] == (2, False)


def test_save_when_the_threads_cannot_be_read(db, monkeypatch):
    """Fallback: the documents are saved without the fields and their threads computed after the save."""
    async def broken(docs):
        raise RuntimeError('no index')

    async def go():
        await mlp_main.save_documents([doc('mx08:AA01', '<f@example.com>', 0), doc('mx09:AA02', '<f@example.com>', 1)])
        monkeypatch.setattr(threads, 'assign', broken)
        totals = await mlp_main.save_documents([doc('mx07:AA00', '<f@example.com>', -1), doc('mx07:NOID', '', 0)])
        return totals, await _threads()

    totals, after = run(go())
    assert totals['inserted'] == 2 and totals['errors'] == 0
    assert after == {'mx07:AA00': (3, True), 'mx08:AA01': (3, False), 'mx09:AA02': (3, False), 'mx07:NOID': (1, True)}


def test_save_when_the_other_entries_cannot_be_updated(db, monkeypatch):
    """The saved documents carry their fields; if the updates of the others fail, the threads are recomputed."""
    async def broken(changes):
        raise RuntimeError('write failed')

    async def go():
        await mlp_main.save_documents([doc('mx08:AA01', '<w@example.com>', 0)])
        monkeypatch.setattr(threads, 'write', broken)
        await mlp_main.save_documents([doc('mx07:AA00', '<w@example.com>', -1)])
        return await _threads()

    assert run(go()) == {'mx07:AA00': (2, True), 'mx08:AA01': (2, False)}


def test_sub_millisecond_times_keep_their_order(db):
    """Python keeps microseconds, RethinkDB about milliseconds: a re-save must not reorder the thread."""
    async def go():
        a = doc('mx09:AA01', '<ms@example.com>', 0.0004)     # same millisecond as mx08:BB01 once stored
        b = doc('mx08:BB01', '<ms@example.com>', 0.0001)
        await mlp_main.save_documents([a])
        await mlp_main.save_documents([b])
        first = await _threads()
        again = await mlp_main.save_documents([doc('mx09:AA01', '<ms@example.com>', 0.0004),
                                               doc('mx08:BB01', '<ms@example.com>', 0.0001)])
        return first, again, await threads.refresh(['ms@example.com']), await _threads()

    first, again, refreshed, after = run(go())
    assert first == after == {'mx08:BB01': (2, True), 'mx09:AA01': (2, False)}     # same time: lower id first
    assert again['unchanged'] == 2
    assert not refreshed.get('updated')


def test_housekeeping_and_stub_deletes(db, monkeypatch):
    now = datetime.now(timezone.utc)

    async def go():
        old = now - timedelta(days=40)
        await mlp_main.save_documents([
            doc('mx08:OLD1', '<h@example.com>', 0, timestamp=old),
            doc('mx09:NEW1', '<h@example.com>', 0, timestamp=now - timedelta(days=1)),
            doc('mx09:NEW2', '<h@example.com>', 0, timestamp=now - timedelta(hours=1)),
            doc('mx08:OLD2', '<gone@example.com>', 0, timestamp=old),
        ])
        res = await mlp_main.housekeeping(30)
        after_hk = await _threads()
        # a milter hand-off moves the discarded reception to handoff_stubs (mlp.handoff.store_stubs)
        await handoff.store_stubs([doc('mx09:NEW1', '<h@example.com>', 0, merged_into='mx09:NEW2')])
        return res, after_hk, await _threads()

    res, after_hk, after_stub = run(go())
    assert res['deleted'] == 2
    assert after_hk == {'mx09:NEW1': (2, True), 'mx09:NEW2': (2, False)}
    assert after_stub == {'mx09:NEW2': (1, True)}


def test_exchange_online_purge(db):
    async def go():
        await mlp_main.save_documents([
            doc('mx08:AA01', '<p@example.com>', 5),
            doc('tenant-a:t1', '<p@example.com>', 0, service='exchange-online', host='tenant-a'),
        ])
        before = await _threads()
        await mlp_main.purge_exchange_online('tenant-a', delete=True)
        return before, await _threads()

    before, after = run(go())
    assert before == {'mx08:AA01': (2, False), 'tenant-a:t1': (2, True)}
    assert after == {'mx08:AA01': (1, True)}


def test_backfill_is_resumable_and_idempotent(db):
    docs = [doc(f'mx08:Q{i:03d}', f'<m{i % 7}@example.com>', i) for i in range(40)]
    docs += [doc('mx09:NOID', None, 1), doc('mx09:STALE', '<m0@example.com>', -5)]

    async def go():
        db_, conn, _ = await core.get_rethink()
        # documents of a database imported before 2.8: no thread fields at all
        await db_.table('sent_mail').insert(docs).run(conn)
        await db_.table('sent_mail').index_wait().run(conn)
        part = await threads.backfill(batch=5, budget=0)    # interrupted after one batch
        middle = await _threads()
        rest = await threads.backfill(batch=5)
        done = await _threads()
        nothing = await threads.backfill(batch=5)
        return part, middle, rest, done, nothing

    part, middle, rest, done, nothing = run(go())
    assert part['left'] > 0 and any(v == (None, None) for v in middle.values())
    assert 'left' not in rest
    assert done['mx09:NOID'] == (1, True)
    assert done['mx09:STALE'] == (7, True)               # m0: Q000, Q007, ... Q035 and STALE (earliest)
    assert done['mx08:Q000'] == (7, False)
    assert done['mx08:Q001'] == (6, True) and done['mx08:Q008'] == (6, False)
    assert sum(1 for v in done.values() if v[1]) == 8      # 7 Message-IDs + the one without
    assert not nothing                                     # nothing left: no work, no log


def test_message_key_matches_the_index(db):
    """The Python key and the index agree (RethinkDB lowers ASCII letters only)."""
    from rethinkdb import r as rq
    mids = ['<Ünïcode-ÄB@Example.COM>', 'plain@EXAMPLE.org', '<x@y>']

    async def go():
        db_, conn, _ = await core.get_rethink()
        return [await rq.expr({'message_id': m}).do(threads.key_expr).run(conn) for m in mids]

    assert run(go()) == [core.message_key(m) for m in mids]
