"""
Exchange Online documents through the real save path (RethinkDB) and the web API, and how main() runs the Exchange
Online import next to the mail logs.
"""
from datetime import timedelta

import pytest

from mlp import exchange_online as exo
from mlp import main as mlp_main
from mlp import settings
from mlp.main import save_documents
from api.api_helpers import ts
from exo_fake import NOW, SECRET_TENANT, FakeGraph, rec, write_config

pytestmark = pytest.mark.asyncio


@pytest.fixture
def exo_config(monkeypatch, tmp_path):
    write_config(tmp_path, SECRET_TENANT)
    monkeypatch.setattr(settings, 'import_exchange_online', True)
    monkeypatch.setattr(settings, 'exchange_online_config', str(tmp_path / 'tenants.toml'))
    monkeypatch.setattr(settings, 'exchange_online_state', str(tmp_path / 'state.json'))
    monkeypatch.setattr(settings, 'exchange_online_interval', 5)
    monkeypatch.setattr(settings, 'exchange_online_initial_days', 1)
    monkeypatch.setattr(settings, 'exchange_online_max_details', 20)
    monkeypatch.setattr(settings, 'hidden_recipients', [])
    monkeypatch.setattr(settings, 'ignore_domains', [])
    return tmp_path


POSTFIX = {
    'id': 'mx08:AB12', 'host': 'mx08', 'queue_id': 'AB12', 'service': 'submission',
    'message_id': 't-1@example.com',     # Postfix logs it without <>
    'timestamp': ts('2026-12-14T11:29:58Z'), 'mail_from': 'alice@example.com', 'mail_to': 'bob@example.org',
    'subject': 'Quarterly report', 'status': {'code': 'sent', 'message': ''}, 'recipients': [], 'lines': [],
}


async def test_tenant_documents_are_saved_listed_and_related(authed, db, exo_config):
    d, conn = db
    await d.table('sent_mail').insert(POSTFIX).run(conn)
    graph = FakeGraph([rec('t-1', 'bob@example.org', status='Pending', toIP='192.0.2.20'),
                       rec('t-1', 'carol@example.org', status='Failed', at='2026-12-14T11:30:05Z')],
                      details={'carol@example.org': [{'dateTime': '2026-12-14T11:30:04Z', 'event': 'Fail',
                                                      'action': 'Drop', 'description': '550 5.1.10 Recipient not found'}]})
    (res,) = await exo.run_import(save_documents, now=NOW, transport=graph, clock=lambda: 0.0)
    assert (res.error, res.documents) == ('', 1)
    doc_id = 'tenant-a:' + exo.queue_id_of(exo.group_key(graph.rows[0]))

    doc = await (await authed.get(f'/api/emails/{doc_id}')).get_json()
    assert doc['host'] == 'tenant-a' and doc['service'] == 'exchange-online' and doc['queue_id'] == doc_id.split(':')[1]
    assert doc['status']['code'] == 'bounced' and doc['multiple'] is True
    assert 'bob@example.org' in doc['mail_to'] and 'carol@example.org' in doc['mail_to']   # JSON list (multiple)
    assert doc['first_attempt'].startswith('2026-12-14T11:30:00') and doc['last_attempt'] >= doc['first_attempt']
    assert doc['message_id'] == '<t-1@example.com>' and doc['subject'] == 'Quarterly report'
    assert any('Recipient not found' in line['message'] for line in doc['lines'])

    listed = await (await authed.get('/api/emails?host__eq=tenant-a&order=timestamp')).get_json()
    assert [e['id'] for e in listed['result']] == [doc_id] and 'lines' not in listed['result'][0]
    facets = await (await authed.get('/api/facets')).get_json()
    assert 'tenant-a' in facets['hosts'] and 'exchange-online' in facets['services']

    related = await (await authed.get(f'/api/related/{doc_id}')).get_json()
    assert [r['id'] for r in related['result']] == ['mx08:AB12']
    related = await (await authed.get('/api/related/mx08:AB12')).get_json()
    assert [r['id'] for r in related['result']] == [doc_id]

    # a later run: bob is delivered now - the whole recipient list is replaced, carol's events stay
    graph.rows[0] = rec('t-1', 'bob@example.org', status='Delivered', toIP='192.0.2.20')
    (res,) = await exo.run_import(save_documents, now=NOW + timedelta(minutes=6), transport=graph, clock=lambda: 0.0)
    assert res.documents == 1
    doc = await (await authed.get(f'/api/emails/{doc_id}')).get_json()
    codes = {r['to']: r['status']['code'] for r in doc['recipients']}
    assert codes == {'bob@example.org': 'sent', 'carol@example.org': 'bounced'}
    assert any('Recipient not found' in line['message'] for line in doc['lines'])


async def test_quarantined_is_a_status_of_its_own(authed, db, exo_config):
    graph = FakeGraph([rec('t-q', 'bob@example.org', status='Quarantined', at='2026-12-14T11:31:00Z')])
    (res,) = await exo.run_import(save_documents, now=NOW, transport=graph, clock=lambda: 0.0)
    assert res.documents == 1
    listed = await (await authed.get('/api/emails?status.code__eq=quarantined')).get_json()
    assert [(e['host'], e['status']['code']) for e in listed['result']] == [('tenant-a', 'quarantined')]
    facets = await (await authed.get('/api/facets')).get_json()
    assert 'quarantined' in facets['statuses']
    by_host = await (await authed.get('/api/stats?by_host=1&host__eq=tenant-a')).get_json()
    assert [(h['host'], h['count'], h['reject']) for h in by_host] == [('tenant-a', 1, 1)]
    count = await (await authed.get('/api/stats?statuses=quarantined')).get_json()
    assert count == {'quarantined': 1}


async def test_documents_of_2_7_0_are_purged(db, exo_config):
    """The first run of 2.7.1 deletes the per-trace-id documents of the tenant and reads their time again."""
    d, conn = db
    old = dict(POSTFIX, id='tenant-a:t-1', host='tenant-a', queue_id='t-1', service='exchange-online',
               timestamp=ts('2026-12-14T09:00:00Z'))
    other = dict(POSTFIX, id='tenant-b:t-9', host='tenant-b', queue_id='t-9', service='exchange-online')
    await d.table('sent_mail').insert([POSTFIX, old, other]).run(conn)
    (exo_config / 'state.json').write_text(
        '{"tenants": {"tenant-a": {"last_end": "2026-12-14T11:00:00Z", "traces": {}}}}')
    graph = FakeGraph([rec('t-1', 'bob@example.org', at='2026-12-14T09:00:00Z')], page_size=50)
    (res,) = await exo.run_import(save_documents, now=NOW, transport=graph, clock=lambda: 0.0,
                                  purge=mlp_main.purge_exchange_online)
    assert res.documents == 1
    ids = set(await d.table('sent_mail').get_field('id').coerce_to('array').run(conn))
    assert 'mx08:AB12' in ids and 'tenant-a:t-1' not in ids
    assert {i for i in ids if i.startswith('tenant-')} == {
        'tenant-b:t-9', 'tenant-a:' + exo.queue_id_of(exo.group_key(graph.rows[0]))}


# --- main() ------------------------------------------------------------------------------------------------------------

@pytest.fixture
def fake_run_import(monkeypatch):
    calls = []

    async def fake(save, **kw):
        calls.append(save)
        return []
    monkeypatch.setattr(exo, 'run_import', fake)
    monkeypatch.setattr(settings, 'gui_refresh_block', False)
    monkeypatch.setattr(mlp_main, '_housekeeping_days', lambda: None)
    return calls


async def test_main_without_mail_logs_imports_exchange_online(db, exo_config, fake_run_import, monkeypatch, caplog):
    monkeypatch.setattr(mlp_main, 'resolve_log_files', lambda: [])
    await mlp_main.main()
    assert fake_run_import == [save_documents]
    assert 'importing Exchange Online only' in caplog.text and 'No log files found' not in caplog.text


async def test_main_kill_switch(db, exo_config, fake_run_import, monkeypatch, caplog):
    monkeypatch.setattr(mlp_main, 'resolve_log_files', lambda: [])
    monkeypatch.setattr(settings, 'import_exchange_online', False)
    await mlp_main.main()
    assert fake_run_import == [] and 'IMPORT_EXCHANGE_ONLINE=false' in caplog.text


async def test_main_runs_exchange_online_after_a_failed_mail_log_import(db, exo_config, fake_run_import, monkeypatch):
    monkeypatch.setattr(mlp_main, 'resolve_log_files', lambda: ['/nonexistent/mail.log'])

    async def broken(files):
        raise RuntimeError('mail log import failed')
    monkeypatch.setattr(mlp_main, 'import_mail_logs', broken)
    with pytest.raises(RuntimeError):
        await mlp_main.main()
    assert fake_run_import == [save_documents]


async def test_main_survives_an_exchange_online_crash(db, exo_config, monkeypatch, caplog):
    monkeypatch.setattr(mlp_main, 'resolve_log_files', lambda: [])
    monkeypatch.setattr(settings, 'gui_refresh_block', False)
    monkeypatch.setattr(mlp_main, '_housekeeping_days', lambda: None)

    async def crash(save, **kw):
        raise ValueError('boom')
    monkeypatch.setattr(exo, 'run_import', crash)
    await mlp_main.main()
    assert 'Exchange Online import failed' in caplog.text
