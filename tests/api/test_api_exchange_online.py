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

    doc = await (await authed.get('/api/emails/tenant-a:t-1')).get_json()
    assert doc['host'] == 'tenant-a' and doc['service'] == 'exchange-online' and doc['queue_id'] == 't-1'
    assert doc['status']['code'] == 'bounced' and doc['multiple'] is True
    assert 'bob@example.org' in doc['mail_to'] and 'carol@example.org' in doc['mail_to']   # JSON list (multiple)
    assert doc['first_attempt'].startswith('2026-12-14T11:30:00') and doc['last_attempt'] >= doc['first_attempt']
    assert doc['message_id'] == '<t-1@example.com>' and doc['subject'] == 'Quarterly report'
    assert any('Recipient not found' in line['message'] for line in doc['lines'])

    listed = await (await authed.get('/api/emails?host__eq=tenant-a&order=timestamp')).get_json()
    assert [e['id'] for e in listed['result']] == ['tenant-a:t-1'] and 'lines' not in listed['result'][0]
    facets = await (await authed.get('/api/facets')).get_json()
    assert 'tenant-a' in facets['hosts'] and 'exchange-online' in facets['services']

    related = await (await authed.get('/api/related/tenant-a:t-1')).get_json()
    assert [r['id'] for r in related['result']] == ['mx08:AB12']
    related = await (await authed.get('/api/related/mx08:AB12')).get_json()
    assert [r['id'] for r in related['result']] == ['tenant-a:t-1']

    # a later run: bob is delivered now - the whole recipient list is replaced, carol's events stay
    graph.rows[0] = rec('t-1', 'bob@example.org', status='Delivered', toIP='192.0.2.20')
    (res,) = await exo.run_import(save_documents, now=NOW + timedelta(minutes=6), transport=graph, clock=lambda: 0.0)
    assert res.documents == 1
    doc = await (await authed.get('/api/emails/tenant-a:t-1')).get_json()
    codes = {r['to']: r['status']['code'] for r in doc['recipients']}
    assert codes == {'bob@example.org': 'sent', 'carol@example.org': 'bounced'}
    assert any('Recipient not found' in line['message'] for line in doc['lines'])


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
