"""Milter hand-off (``MERGE_MILTER_HANDOFF``): a reception discarded by a milter merged into the copy injected again."""
import asyncio
import copy
from datetime import timedelta

import pytest

from conftest import fixture_path

from mlp import settings
from mlp import main as mlp_main
from mlp.handoff import STUB_TABLE, is_reinjected, is_stub, linked_ids, merge_milter_handoffs
from mlp.incremental import IncrementalImport
from mlp.main import LogImporter, build_documents

FIXTURE = fixture_path('postfix_milter_handoff.log')
A1, B1, A2, B2, A3 = 'mx9:4jkQ1x2HbczBQwC', 'mx9:4jkQ1y7NmdzBQwD', 'mx9:4jkQ2b5PqrzBQwF', 'mx9:4jkQ2c9TvwzBQwG', \
    'mx9:4jkQ3d1XyfzBQwH'
X, Y, W = 'mx9:C1D2E3F4A5', 'mx9:C1D2E3F4B6', 'mx9:D7E8F9A0B1'


def _docs(path=FIXTURE):
    imp = LogImporter()
    imp.feed_file(str(path))
    return build_documents(imp.result())


def _merged(docs, lookup=None):
    stubs, stats = asyncio.run(merge_milter_handoffs(docs, lookup))
    return {d['id']: d for d in docs}, stubs, stats


def test_kinds_of_messages():
    docs = {d['id']: d for d in _docs()}
    assert {k for k, d in docs.items() if is_stub(d)} == {A1, A2, A3}
    assert {k for k, d in docs.items() if is_reinjected(d)} == {B1, B2, Y}
    assert linked_ids(docs[B1]) == [A1]
    # the reception's own Received header names its own queue id only
    assert linked_ids(docs[A1]) == []


def test_merge_in_one_run():
    docs, stubs, stats = _merged(_docs())
    assert stats == {'merged': 2, 'from_earlier_runs': 0}
    assert sorted((s['id'], s['merged_into']) for s in stubs) == [(A1, B1), (A2, B2)]
    assert A1 not in docs and A2 not in docs
    b = docs[B1]
    assert b['handoff_queue_id'] == '4jkQ1x2HbczBQwC'
    assert b['client'] == {'host': 'unknown', 'ip': '192.0.2.10'}
    assert (b['service'], b['sasl_method'], b['sasl_username'], b['tls']) == ('submission', 'PLAIN', 'alice@example.com', True)
    assert b['status']['code'] == 'sent' and b['relay']['host'] == 'mx.example.net'
    assert b['subject'] == 'Quarterly report' and b['size'] == 2.0
    assert len(b['lines']) == 14 and b['lines'][0]['queue_id'] == '4jkQ1x2HbczBQwC'
    assert [line['timestamp'] for line in b['lines']] == sorted(line['timestamp'] for line in b['lines'])
    assert b['first_attempt'] == b['timestamp'] == b['lines'][0]['timestamp']
    assert b['last_attempt'] == b['lines'][-1]['timestamp']
    # Message-ID only (no Received header logged)
    assert docs[B2]['handoff_queue_id'] == '4jkQ2b5PqrzBQwF' and docs[B2]['client']['ip'] == '192.0.2.20'
    # a discard that is never injected again stays as it is
    assert docs[A3]['status']['message'].startswith('milter-discard:') and 'handoff_queue_id' not in docs[A3]
    # an after-queue content filter (same Message-ID, but the first message was delivered) and local mail: untouched
    for k in (X, Y, W):
        assert 'handoff_queue_id' not in docs[k]
    assert docs[Y]['client'] == {'host': 'localhost', 'ip': '127.0.0.1'}


def test_received_header_wins_over_message_id_order():
    docs = _docs()
    by_id = {d['id']: d for d in docs}
    # an earlier discard with the same Message-ID: by Message-ID alone it would be taken first
    early = copy.deepcopy(by_id[A1])
    early['id'], early['queue_id'] = 'mx9:4jkQ0b2CdfzBQwB', '4jkQ0b2CdfzBQwB'
    for k in ('timestamp', 'first_attempt', 'last_attempt'):
        early[k] = early[k] - timedelta(seconds=5)
    docs.append(early)
    merged, stubs, _ = _merged(docs)
    assert merged[B1]['handoff_queue_id'] == '4jkQ1x2HbczBQwC'
    assert 'mx9:4jkQ0b2CdfzBQwB' in merged


def test_message_id_needs_the_window_and_the_same_host():
    docs = _docs()
    by_id = {d['id']: d for d in docs}
    for line in by_id[B2]['lines']:
        line['timestamp'] = line['timestamp'] + timedelta(hours=2)
    by_id[B2]['first_attempt'] += timedelta(hours=2)
    merged, _, _ = _merged(docs)
    assert 'handoff_queue_id' not in merged[B2] and A2 in merged

    docs = _docs()
    by_id = {d['id']: d for d in docs}
    by_id[B2]['host'] = 'mx8'
    merged, _, _ = _merged(docs)
    assert 'handoff_queue_id' not in merged[B2] and A2 in merged


def test_discarded_message_is_not_kept_as_unfinished(tmp_path):
    inc = IncrementalImport(state_file=str(tmp_path / 'state.json'))
    inc.run([FIXTURE])
    pending = inc.new_state['pending']
    assert not any(k in pending for k in (A1, A2, A3))


def test_timestamp_convert_is_ignored(monkeypatch, caplog):
    assert settings.mail_log_timestamp_convert is False
    docs = _docs()
    assert all(not isinstance(line['timestamp'], str) for d in docs for line in d['lines'])


# ----------------------------------------------------------------------------------------------------------------
# with RethinkDB: the halves in different runs

from test_import import _rethink_up, _reset_connection, _drop_db  # noqa: E402

needs_db = pytest.mark.skipif(not _rethink_up(), reason='RethinkDB is not reachable')


@pytest.fixture
def db(monkeypatch, tmp_path):
    assert settings.rethink_db.startswith('mlp_test'), 'refusing to run against a non-test database'
    logs = tmp_path / 'logs'
    logs.mkdir()
    monkeypatch.setattr(settings, 'mail_log_path', str(logs))
    monkeypatch.setattr(settings, 'mail_log_filenames', ['mail.log'])
    monkeypatch.setattr(settings, 'gui_refresh_block', False)
    monkeypatch.setattr(settings, 'housekeeping_days', '')
    monkeypatch.setattr(settings, 'resolve_client_names', False)
    monkeypatch.setattr(settings, 'parse_remember_position', True)
    monkeypatch.setattr(settings, 'parse_state_file', str(tmp_path / 'parse_state.json'))
    _reset_connection()
    asyncio.run(_drop_db())
    yield logs
    _reset_connection()
    asyncio.run(_drop_db())


async def _tables():
    from mlp import core
    db, conn, r = await core.get_rethink()
    out = {}
    for t in ('sent_mail', STUB_TABLE):
        rows = await core.run(db.table(t), conn)
        out[t] = {d['id']: d for d in rows}
    return out


def _main():
    async def run():
        await mlp_main.main()
        _reset_connection()
        out = await _tables()
        from mlp import core
        await core.close_rethink()
        return out
    _reset_connection()
    return asyncio.run(run())


def _lines():
    with open(FIXTURE, 'rb') as f:
        return f.read().splitlines(keepends=True)


def _import_in_parts(log_dir, cuts):
    lines = _lines()
    path = log_dir / 'mail.log'
    path.write_bytes(b'')
    prev, out = 0, None
    for c in list(cuts) + [len(lines)]:
        with open(path, 'ab') as f:
            f.write(b''.join(lines[prev:c]))
        prev = c
        out = _main()
    return out


def _cut_after(marker: bytes) -> int:
    return next(i for i, line in enumerate(_lines()) if marker in line) + 1


@needs_db
def test_db_one_run(db):
    out = _import_in_parts(db, [])
    mail, stubs = out['sent_mail'], out[STUB_TABLE]
    assert set(mail) == {B1, B2, A3, X, Y, W}
    assert set(stubs) == {A1, A2} and stubs[A1]['merged_into'] == B1
    assert mail[B1]['handoff_queue_id'] == '4jkQ1x2HbczBQwC' and len(mail[B1]['lines']) == 14


@needs_db
def test_db_halves_in_different_runs(db):
    whole = _import_in_parts(db, [])
    asyncio.run(_drop_db())
    (db / 'mail.log').unlink()
    (db.parent / 'parse_state.json').unlink()
    # run 1 ends after the discard, run 2 after the first (deferred) delivery attempt, run 3 has the rest:
    # the deferred message is rebuilt from its own lines in run 3 and must be merged again
    cuts = [_cut_after(b'4jkQ1x2HbczBQwC: milter-discard'), _cut_after(b'status=deferred')]
    split = _import_in_parts(db, cuts)
    assert split['sent_mail'] == whole['sent_mail']
    assert split[STUB_TABLE] == whole[STUB_TABLE]


@needs_db
def test_db_every_two_run_split_gives_the_same_result(db):
    whole = _import_in_parts(db, [])
    n = len(_lines())
    for cut in range(1, n, 3):
        asyncio.run(_drop_db())
        (db / 'mail.log').unlink()
        (db.parent / 'parse_state.json').unlink()
        split = _import_in_parts(db, [cut])
        assert split['sent_mail'] == whole['sent_mail'], cut
        assert split[STUB_TABLE] == whole[STUB_TABLE], cut


@needs_db
def test_db_full_reads_are_stable(db, monkeypatch):
    monkeypatch.setattr(settings, 'parse_remember_position', False)
    (db / 'mail.log').write_bytes(b''.join(_lines()[:_cut_after(b'4jkQ1x2HbczBQwC: milter-discard')]))
    first = _main()
    assert A1 in first['sent_mail']          # nothing injected again yet: the discard is shown
    (db / 'mail.log').write_bytes(b''.join(_lines()))
    second = _main()
    third = _main()
    assert A1 not in second['sent_mail'] and A2 not in second['sent_mail']
    assert second == third
    assert second['sent_mail'][B1]['client']['ip'] == '192.0.2.10'


@needs_db
def test_db_setting_off(db, monkeypatch):
    monkeypatch.setattr(settings, 'merge_milter_handoff', False)
    out = _import_in_parts(db, [])
    assert {A1, A2, B1, B2} <= set(out['sent_mail']) and not out[STUB_TABLE]
    assert out['sent_mail'][B1]['client']['host'] == 'localhost'


async def _put_stubs(rows):
    from mlp import core
    db, conn, r = await core.get_rethink()
    await db.table(STUB_TABLE).insert(rows).run(conn)
    await core.close_rethink()


def _old_stub(doc_id, merged_into, days):
    from datetime import datetime, timezone
    t = datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc) - timedelta(days=days)
    qid = doc_id.split(':', 1)[1]
    return {'id': doc_id, 'queue_id': qid, 'host': 'mx9', 'merged_into': merged_into, 'timestamp': t,
            'first_attempt': t, 'last_attempt': t, 'message_id': 'old-%s@example.org' % qid, 'lines': [],
            'client': {'host': 'unknown', 'ip': '192.0.2.99'},
            'status': {'code': 'unknown', 'message': 'milter-discard: milter triggers DISCARD action'}}


@needs_db
def test_db_reused_queue_ids_are_not_taken_for_old_receptions(db):
    # receptions merged weeks ago whose queue ids come again: one with A3's id (a new discard, never injected again)
    # and one merged into a message with B2's id
    _reset_connection()
    asyncio.run(_put_stubs([_old_stub(A3, 'mx9:OLDMESSAGE1', 20), _old_stub('mx9:4jkQ0a1BcdzBQwA', B2, 20)]))
    out = _import_in_parts(db, [])
    mail = out['sent_mail']
    assert A3 in mail and mail[A3]['client']['ip'] == '192.0.2.40'
    assert mail[B2]['handoff_queue_id'] == '4jkQ2b5PqrzBQwF' and mail[B2]['client']['ip'] == '192.0.2.20'


@needs_db
def test_db_housekeeping_removes_old_receptions(db, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(settings, 'housekeeping_days', '7')
    old = _old_stub('mx9:4jkQ0a1BcdzBQwA', 'mx9:OLDMESSAGE1', 0)
    old['timestamp'] = datetime.now(timezone.utc) - timedelta(days=30)
    recent = _old_stub('mx9:4jkQ0a2BcdzBQwB', 'mx9:OLDMESSAGE2', 0)
    recent['timestamp'] = datetime.now(timezone.utc) - timedelta(days=1)
    _reset_connection()
    asyncio.run(_put_stubs([old, recent]))
    (db / 'mail.log').write_bytes(b'')
    out = _main()
    assert set(out[STUB_TABLE]) == {'mx9:4jkQ0a2BcdzBQwB'}
