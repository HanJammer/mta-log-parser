"""Incremental import (``PARSE_REMEMBER_POSITION``): read positions, rotation, unfinished messages across runs."""
import asyncio
import gzip
import json
import logging
import os
import shutil
from collections import Counter

import pytest

from conftest import fixture_path

from mlp import settings
from mlp import main as mlp_main
from mlp.incremental import IncrementalImport
from mlp.main import LogImporter, build_documents

FIXTURE = fixture_path('postfix_rfc3339.log')


def _read(path=FIXTURE) -> bytes:
    with open(path, 'rb') as f:
        return f.read()


def _full_docs(*paths) -> dict:
    """Documents of a full (non-incremental) import of ``paths``."""
    imp = LogImporter()
    for p in paths:
        assert imp.feed_file(str(p))
    return {d['id']: d for d in build_documents(imp.result())}


def _merge(store: dict, docs):
    """What ``insert(conflict='update')`` does: top-level fields of the new document replace the stored ones."""
    for d in docs:
        store.setdefault(d['id'], {}).update(d)
    return store


def _run(state_file, *files):
    inc = IncrementalImport(state_file=str(state_file))
    out = inc.run([str(f) for f in files])
    docs = build_documents(out)
    inc.commit()
    return inc, out, docs


def _write(path, data: bytes, mode='wb'):
    with open(path, mode) as f:
        f.write(data)


def _append(path, data: bytes):
    _write(path, data, 'ab')


def _line_starts(data: bytes):
    pos = [0]
    for i, b in enumerate(data):
        if b == 0x0A and i + 1 < len(data):
            pos.append(i + 1)
    return pos


@pytest.fixture
def state(tmp_path):
    return tmp_path / 'instance' / 'parse_state.json'


# ----------------------------------------------------------------------------------------------------------------------
# A message split across runs gives the same document as a full import
# ----------------------------------------------------------------------------------------------------------------------

_SMTPD_TLS = b'''\
2026-10-26T09:00:00.000000+00:00 mx1 postfix/smtpd[300]: connect from unknown[192.0.2.30]
2026-10-26T09:00:00.100000+00:00 mx1 postfix/smtpd[300]: Anonymous TLS connection established from unknown[192.0.2.30]: TLSv1.3 with cipher TLS_AES_256_GCM_SHA384 (256/256 bits)
2026-10-26T09:00:00.200000+00:00 mx1 postfix/smtpd[300]: 5A6B7C8D9E0: client=unknown[192.0.2.30]
2026-10-26T09:00:00.300000+00:00 mx1 postfix/qmgr[2]: 5A6B7C8D9E0: from=<alice@example.com>, size=100, nrcpt=2 (queue active)
2026-10-26T09:00:00.400000+00:00 mx1 postfix/smtpd[300]: disconnect from unknown[192.0.2.30] ehlo=2 starttls=1 mail=1 rcpt=2 data=1 quit=1 commands=8
2026-10-26T09:00:00.500000+00:00 mx1 postfix/local[301]: 5A6B7C8D9E0: to=<bob@example.com>, relay=local, delay=0.3, delays=0.2/0/0/0.1, dsn=2.0.0, status=sent (delivered to mailbox)
2026-10-26T09:00:00.600000+00:00 mx1 postfix/local[301]: 5A6B7C8D9E0: to=<carol@example.com>, orig_to=<staff@example.com>, relay=local, delay=0.4, delays=0.2/0/0/0.2, dsn=2.0.0, status=sent (delivered to mailbox)
2026-10-26T09:00:00.700000+00:00 mx1 postfix/qmgr[2]: 5A6B7C8D9E0: removed
'''


@pytest.mark.parametrize('legacy_status', [False, True])
@pytest.mark.parametrize('name', ['fixture', 'smtpd_tls'])
def test_every_cut_gives_the_full_documents(tmp_path, monkeypatch, name, legacy_status):
    """
    Cut a log at every line boundary and inside every line: two runs = one full import. ``smtpd_tls``: the TLS session
    of the client is only known from a line of the first run; legacy status: the multiple-recipients detection
    continues across the cut.
    """
    monkeypatch.setattr(settings, 'legacy_multiple_status', legacy_status)
    if name == 'fixture':
        data, full = _read(), _full_docs(FIXTURE)
    else:
        data = _SMTPD_TLS
        _write(tmp_path / 'full.log', data)
        full = _full_docs(tmp_path / 'full.log')
        assert full['mx1:5A6B7C8D9E0']['tls'] is True
        if legacy_status:
            assert full['mx1:5A6B7C8D9E0']['status']['code'] == 'multiple'
    cuts = set()
    for s in _line_starts(data):
        cuts.add(s)
        cuts.add(min(s + 20, len(data)))      # inside the line
    for cut in sorted(cuts):
        d = tmp_path / f'cut{cut}'
        d.mkdir()
        log_file, st = d / 'mail.log', d / 'state.json'
        _write(log_file, data[:cut])
        store = _merge({}, _run(st, log_file)[2])
        _append(log_file, data[cut:])
        store = _merge(store, _run(st, log_file)[2])
        assert store == full, f'cut at byte {cut}'


def test_three_runs_tls_and_multiple_recipients(tmp_path, state):
    """
    TLS established + client= in run 1, disconnect and delivery in run 2, the rest in run 3: the carried TLS session
    and the legacy multiple-recipients detection give the documents of a full import.
    """
    data = _read()
    lines = data.splitlines(keepends=True)
    log_file = tmp_path / 'mail.log'
    full = _full_docs(FIXTURE)
    a = next(i for i, l in enumerate(lines) if b'25CF61E7BCF: client=' in l) + 1
    b = next(i for i, l in enumerate(lines) if b'to=<bob@example.com>' in l) + 1
    _write(log_file, b''.join(lines[:a]))
    _, out1, docs1 = _run(state, log_file)
    assert docs1 and all(d['id'] != 'mx1:1A2B3C4D5E6' for d in docs1)
    _append(log_file, b''.join(lines[a:b]))
    _, out2, docs2 = _run(state, log_file)
    assert out2['stats']['replayed_messages'] == 1
    _append(log_file, b''.join(lines[b:]))
    _, out3, docs3 = _run(state, log_file)
    store = _merge(_merge(_merge({}, docs1), docs2), docs3)
    assert store == full
    assert store['mx1:25CF61E7BCF']['tls'] is True
    assert len(store['mx1:25CF61E7BCF']['lines']) == 7
    # 1A2B3C4D5E6 (two deliveries split between run 2 and 3) is a multi-recipient message in both imports
    assert store['mx1:1A2B3C4D5E6']['multiple'] is True


def test_unfinished_messages_are_kept_until_removed(tmp_path, state):
    data = _read()
    lines = data.splitlines(keepends=True)
    log_file = tmp_path / 'mail.log'
    cut = next(i for i, l in enumerate(lines) if b'25CF61E7BCF: removed' in l)
    _write(log_file, b''.join(lines[:cut]))
    inc, _, _ = _run(state, log_file)
    pending = json.loads(state.read_text())['pending']
    # the NOQUEUE reject before the cut is a complete record: never pending
    assert set(pending) == {'mx1:25CF61E7BCF'}
    assert len(pending['mx1:25CF61E7BCF']['lines']) == 6
    _append(log_file, b''.join(lines[cut:]))
    _run(state, log_file)
    assert 'mx1:25CF61E7BCF' not in json.loads(state.read_text())['pending']


# ----------------------------------------------------------------------------------------------------------------------
# Read positions and rotation
# ----------------------------------------------------------------------------------------------------------------------

def _split3(data: bytes):
    starts = _line_starts(data)
    return starts[len(starts) // 3], starts[2 * len(starts) // 3]


def test_partial_last_line_is_left_for_the_next_run(tmp_path, state):
    data = _read()
    log_file = tmp_path / 'mail.log'
    starts = _line_starts(data)
    cut = starts[10] + 30
    _write(log_file, data[:cut])
    _, out, _ = _run(state, log_file)
    assert out['stats']['lines'] == 10
    assert json.loads(state.read_text())['files'][0]['offset'] == starts[10]
    _append(log_file, data[cut:])
    _, out, _ = _run(state, log_file)
    assert out['stats']['lines'] == len(data.splitlines()) - 10


def test_no_new_lines(tmp_path, state):
    log_file = tmp_path / 'mail.log'
    _write(log_file, _read())
    _run(state, log_file)
    _, out, docs = _run(state, log_file)
    assert out['stats'].get('lines', 0) == 0 and docs == []


def test_rename_rotation(tmp_path, state):
    data = _read()
    a, b = _split3(data)
    log_file, rotated = tmp_path / 'mail.log', tmp_path / 'mail.log.1'
    _write(log_file, data[:a])
    store = _merge({}, _run(state, log_file)[2])
    # more lines are written, then the file is renamed and a new one started
    _append(log_file, data[a:b])
    os.replace(log_file, rotated)
    _write(log_file, data[b:])
    _, out, docs = _run(state, rotated, log_file)
    assert out['stats']['lines'] == len(data[a:].splitlines())
    assert _merge(store, docs) == _full_docs(FIXTURE)
    files = json.loads(state.read_text())['files']
    assert [(os.path.basename(f['path']), f['offset']) for f in files] == [('mail.log.1', b), ('mail.log', len(data) - b)]


def test_copytruncate(tmp_path, state):
    data = _read()
    a, b = _split3(data)
    log_file, copy = tmp_path / 'mail.log', tmp_path / 'mail.log.1'
    _write(log_file, data[:a])
    store = _merge({}, _run(state, log_file)[2])
    _append(log_file, data[a:b])
    shutil.copyfile(log_file, copy)
    _write(log_file, data[b:])          # truncated, then new lines
    _, out, docs = _run(state, copy, log_file)
    assert out['stats']['lines'] == len(data[a:].splitlines())
    assert _merge(store, docs) == _full_docs(FIXTURE)


def test_gz_rotation_and_unchanged_gz_is_not_read_again(tmp_path, state):
    data = _read()
    a, b = _split3(data)
    log_file, gz = tmp_path / 'mail.log', tmp_path / 'mail.log.1.gz'
    _write(log_file, data[:a])
    store = _merge({}, _run(state, log_file)[2])
    _append(log_file, data[a:b])
    with gzip.open(gz, 'wb') as g:
        g.write(_read(log_file))
    os.remove(log_file)
    _write(log_file, data[b:])
    _, out, docs = _run(state, gz, log_file)
    assert out['stats']['lines'] == len(data[a:].splitlines())
    assert _merge(store, docs) == _full_docs(FIXTURE)
    entry = json.loads(state.read_text())['files'][0]
    assert entry['offset'] == b and entry['done'] is True     # decompressed offset
    _, out, _ = _run(state, gz, log_file)
    assert out['stats']['files_unchanged'] == 1 and out['stats'].get('lines', 0) == 0


def test_truncated_file_is_read_from_the_start(tmp_path, state):
    data = _read()
    a, b = _split3(data)
    log_file = tmp_path / 'mail.log'
    _write(log_file, data[:b])
    _run(state, log_file)
    _write(log_file, data[:a])          # same beginning, but shorter than the remembered offset
    _, out, _ = _run(state, log_file)
    assert out['stats']['lines'] == len(data[:a].splitlines())


def test_unknown_file_is_read_completely_and_vanished_files_are_forgotten(tmp_path, state):
    data = _read()
    a, _ = _split3(data)
    one, two = tmp_path / 'one.log', tmp_path / 'two.log'
    _write(one, data[:a])
    _write(two, data[a:])
    _run(state, one)
    _, out, _ = _run(state, two)
    assert out['stats']['lines'] == len(data[a:].splitlines())
    files = json.loads(state.read_text())['files']
    assert [os.path.basename(f['path']) for f in files] == ['two.log']


def test_lines_read_again_are_not_duplicated(tmp_path, state):
    """A file whose position was lost (it was missing for a run) is read from the start: its lines are not doubled."""
    data = _read()
    lines = data.splitlines(keepends=True)
    log_file = tmp_path / 'mail.log'
    cut = next(i for i, l in enumerate(lines) if b'25CF61E7BCF: removed' in l)
    _write(log_file, b''.join(lines[:cut]))
    store = _merge({}, _run(state, log_file)[2])
    _run(state, tmp_path / 'missing.log')          # the file is gone: its position is dropped, pending is kept
    _append(log_file, b''.join(lines[cut:]))
    _, out, docs = _run(state, log_file)
    assert out['stats']['duplicate_lines'] == 6
    assert _merge(store, docs) == _full_docs(FIXTURE)


def test_changed_settings_discard_the_state(tmp_path, state, monkeypatch):
    log_file = tmp_path / 'mail.log'
    _write(log_file, _read())
    _run(state, log_file)
    monkeypatch.setattr(settings, 'hidden_recipients', ['backup@archive.example'])
    _, out, _ = _run(state, log_file)
    assert out['stats']['lines'] == len(_read().splitlines())


def test_corrupt_state_means_a_full_read(tmp_path, state):
    log_file = tmp_path / 'mail.log'
    _write(log_file, _read())
    state.parent.mkdir(parents=True)
    state.write_text('{not json')
    _, out, _ = _run(state, log_file)
    assert out['stats']['lines'] == len(_read().splitlines())
    assert json.loads(state.read_text())['files']


# ----------------------------------------------------------------------------------------------------------------------
# Expiry of unfinished messages
# ----------------------------------------------------------------------------------------------------------------------

_STUCK = '2026-10-01T10:00:00.000000+00:00 mx1 postfix/smtpd[100]: 0A1B2C3D4E5: client=unknown[192.0.2.10]\n'
_LATER = ('{ts} mx1 postfix/smtpd[101]: 9F8E7D6C5B4: client=unknown[192.0.2.11]\n'
          '{ts} mx1 postfix/qmgr[2]: 9F8E7D6C5B4: removed\n')


@pytest.mark.parametrize('later, kept', [('2026-10-07T10:00:00.000000+00:00', True),
                                         ('2026-10-08T10:00:01.000000+00:00', False)])
def test_pending_expiry(tmp_path, state, caplog, later, kept):
    log_file = tmp_path / 'mail.log'
    _write(log_file, _STUCK.encode())
    _run(state, log_file)
    assert 'mx1:0A1B2C3D4E5' in json.loads(state.read_text())['pending']
    _append(log_file, _LATER.format(ts=later).encode())
    with caplog.at_level(logging.INFO, logger='mlp.incremental'):
        _run(state, log_file)
    assert ('mx1:0A1B2C3D4E5' in json.loads(state.read_text())['pending']) is kept
    assert ('Forgot 1 unfinished message' in caplog.text) is not kept


def test_future_timestamp_does_not_expire_pending(tmp_path, state):
    """A line dated in the future (a host with a wrong clock) must not advance the expiry clock."""
    from datetime import datetime, timezone
    now = datetime(2026, 10, 2, tzinfo=timezone.utc)
    log_file = tmp_path / 'mail.log'
    _write(log_file, _STUCK.encode())
    inc = IncrementalImport(state_file=str(state), now=now)
    inc.run([str(log_file)])
    inc.commit()
    _append(log_file, _LATER.format(ts='2031-01-01T00:00:00.000000+00:00').encode())
    inc = IncrementalImport(state_file=str(state), now=now)
    inc.run([str(log_file)])
    inc.commit()
    st = json.loads(state.read_text())
    assert 'mx1:0A1B2C3D4E5' in st['pending']
    assert st['newest'].startswith('2026-10-01')


# ----------------------------------------------------------------------------------------------------------------------
# main(): saving, failed saves, setting off (RethinkDB)
# ----------------------------------------------------------------------------------------------------------------------

from test_import import _rethink_up, _reset_connection, _drop_db  # noqa: E402

needs_db = pytest.mark.skipif(not _rethink_up(), reason='RethinkDB is not reachable')


@pytest.fixture
def db(monkeypatch, tmp_path):
    assert settings.rethink_db.startswith('mlp_test'), 'refusing to run against a non-test database'
    logs = tmp_path / 'logs'
    logs.mkdir()
    monkeypatch.setattr(settings, 'mail_log_path', str(logs))
    monkeypatch.setattr(settings, 'mail_log_filenames', ['mail.log*'])
    monkeypatch.setattr(settings, 'gui_refresh_block', True)
    monkeypatch.setattr(settings, 'housekeeping_days', '')
    monkeypatch.setattr(settings, 'parse_remember_position', True)
    monkeypatch.setattr(settings, 'parse_state_file', str(tmp_path / 'instance' / 'parse_state.json'))
    monkeypatch.setattr(mlp_main, 'lockfile', str(tmp_path / 'processing.lock'))
    _reset_connection()
    asyncio.run(_drop_db())
    yield logs
    _reset_connection()
    asyncio.run(_drop_db())


async def _all_docs():
    from mlp import core
    db, conn, r = await core.get_rethink()
    cur = await db.table('sent_mail').run(conn)
    out = {}
    while await cur.fetch_next():
        d = await cur.next()
        out[d['id']] = d
    return out


def _main_and_fetch():
    async def run():
        await mlp_main.main()
        _reset_connection()
        docs = await _all_docs()
        from mlp import core
        await core.close_rethink()
        return docs
    _reset_connection()
    return asyncio.run(run())


@needs_db
def test_main_split_message_is_saved_complete(db):
    data = _read()
    lines = data.splitlines(keepends=True)
    log_file = db / 'mail.log'
    cut = next(i for i, l in enumerate(lines) if b'to=<john.doe@example.com>' in l)
    _write(log_file, b''.join(lines[:cut]))
    first = _main_and_fetch()
    assert len(first['mx1:25CF61E7BCF']['lines']) == 5
    _append(log_file, b''.join(lines[cut:]))
    second = _main_and_fetch()
    doc = second['mx1:25CF61E7BCF']
    # saving replaces the arrays: the document must have been rebuilt from all of its lines
    assert len(doc['lines']) == 7
    assert [r['to'] for r in doc['recipients']] == ['backup@archive.example', 'john.doe@example.com']
    assert doc['tls'] is True and doc['status']['code'] == 'sent'
    assert len(second) == len(_full_docs(FIXTURE))


@needs_db
def test_main_failed_save_keeps_the_old_state(db, monkeypatch):
    data = _read()
    a, _ = _split3(data)
    log_file = db / 'mail.log'
    state = settings.parse_state_file
    _write(log_file, data[:a])
    _main_and_fetch()
    before = _read(state)
    _append(log_file, data[a:])

    async def failing(docs, batch_size=None):
        return Counter(errors=1)

    real_save = mlp_main.save_documents
    monkeypatch.setattr(mlp_main, 'save_documents', failing)
    _main_and_fetch()
    assert _read(state) == before, 'the state must not move on after a failed save'
    monkeypatch.setattr(mlp_main, 'save_documents', real_save)
    docs = _main_and_fetch()
    assert _read(state) != before
    assert json.loads(_read(state))['files'][0]['offset'] == len(data)
    full = _full_docs(FIXTURE)
    assert set(docs) == set(full)
    assert len(docs['mx1:25CF61E7BCF']['lines']) == 7


@needs_db
def test_main_exception_keeps_the_old_state(db, monkeypatch):
    log_file = db / 'mail.log'
    _write(log_file, _read())

    async def boom(docs, batch_size=None):
        raise RuntimeError('database gone')

    monkeypatch.setattr(mlp_main, 'save_documents', boom)
    with pytest.raises(RuntimeError):
        _main_and_fetch()
    assert not os.path.exists(settings.parse_state_file)


@needs_db
def test_main_setting_off_reads_everything_and_keeps_no_state(db, monkeypatch):
    monkeypatch.setattr(settings, 'parse_remember_position', False)
    log_file = db / 'mail.log'
    _write(log_file, _read())
    calls = []
    real = mlp_main.import_log

    async def spy(files, **kw):
        calls.append(files)
        return await real(files, **kw)

    monkeypatch.setattr(mlp_main, 'import_log', spy)
    first = _main_and_fetch()
    second = _main_and_fetch()
    assert len(calls) == 2
    assert not os.path.exists(settings.parse_state_file)
    assert first.keys() == second.keys() == _full_docs(FIXTURE).keys()


@needs_db
def test_main_other_mta_warns_and_reads_everything(db, monkeypatch, caplog):
    monkeypatch.setattr(settings, 'mta', 'exim')
    shutil.copyfile(fixture_path('exim_mainlog.log'), db / 'mail.log')
    with caplog.at_level(logging.WARNING):
        _main_and_fetch()
    assert 'works with MTA=postfix only' in caplog.text
    assert not os.path.exists(settings.parse_state_file)
