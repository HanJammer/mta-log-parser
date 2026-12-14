"""
Exchange Online message trace import (mlp.exchange_online) against a fake Microsoft Graph: configuration, sign-in with
a secret and with a certificate, paging, mapping of trace records to documents, details, state and the kill switch.
No network and no RethinkDB: documents are handed to a fake ``save``.
"""
import base64
import json
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from mlp import exchange_online as exo
from mlp import settings

from exo_fake import CLIENT_ID, NOW, SECRET_TENANT, TENANT_ID, UTC, FakeGraph, Saver, rec, write_config


@pytest.fixture(autouse=True)
def exo_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'import_exchange_online', True)
    monkeypatch.setattr(settings, 'exchange_online_config', str(tmp_path / 'tenants.toml'))
    monkeypatch.setattr(settings, 'exchange_online_state', str(tmp_path / 'state.json'))
    monkeypatch.setattr(settings, 'exchange_online_interval', 5)
    monkeypatch.setattr(settings, 'exchange_online_overlap_minutes', 60)
    monkeypatch.setattr(settings, 'exchange_online_initial_days', 1)
    monkeypatch.setattr(settings, 'exchange_online_max_details', 20)
    monkeypatch.setattr(settings, 'exchange_online_run_seconds', 120)
    monkeypatch.setattr(settings, 'hidden_recipients', [])
    monkeypatch.setattr(settings, 'ignore_domains', [])
    return tmp_path


def tenant(**kw):
    base = dict(name='tenant-a', tenant_id=TENANT_ID, client_id=CLIENT_ID, client_secret='s3cr3t')
    base.update(kw)
    return exo.Tenant(**base)


# --- configuration -----------------------------------------------------------------------------------------------------

def test_config_secret_and_certificate(exo_settings):
    (exo_settings / 'b.secret').write_text('from-file\n', encoding='utf-8')
    write_config(exo_settings, SECRET_TENANT + f'''
[[tenant]]
name = "tenant-b"
tenant_id = "contoso.example.com"
client_id = "{CLIENT_ID}"
client_secret_file = "b.secret"
details = "all"

[[tenant]]
name = "tenant-c"
tenant_id = "{TENANT_ID}"
client_id = "{CLIENT_ID}"
certificate_file = "c.pem"
enabled = false
''')
    a, b, c = exo.load_tenants(settings.exchange_online_config)
    assert (a.name, a.auth, a.client_secret, a.details) == ('tenant-a', 'secret', 's3cr3t', 'failed')
    assert (b.client_secret, b.details) == ('from-file', 'all')
    assert c.auth == 'certificate' and c.certificate_file == str(exo_settings / 'c.pem') and c.enabled is False
    assert 's3cr3t' not in repr(a)


@pytest.mark.parametrize('text, error', [
    ('[[tenant]]\nname = "a b"\ntenant_id = "t"\nclient_id = "c"\nclient_secret = "s"', '"name"'),
    ('[[tenant]]\nname = "a"\nclient_id = "c"\nclient_secret = "s"', '"tenant_id" is missing'),
    ('[[tenant]]\nname = "a"\ntenant_id = "t"\nclient_id = "c"', 'either a client secret or a certificate_file'),
    ('[[tenant]]\nname = "a"\ntenant_id = "t"\nclient_id = "c"\nclient_secret = "s"\ncertificate_file = "x.pem"',
     'either a client secret or a certificate_file'),
    ('[[tenant]]\nname = "a"\ntenant_id = "t"\nclient_id = "c"\nclient_secret = "s"\n'
     '[[tenant]]\nname = "A"\ntenant_id = "t"\nclient_id = "c"\nclient_secret = "s"', 'used twice'),
    ('[[tenant]]\nname = "a"\ntenant_id = "t"\nclient_id = "c"\nclient_secret = "s"\nsecret = "x"', 'unknown setting'),
    ('[[tenant]]\nname = "a"\ntenant_id = "t"\nclient_id = "c"\nclient_secret = "s"\ndetails = "some"', '"details"'),
    ('[[tenant]\n', 'not valid TOML'),
])
def test_config_errors(exo_settings, text, error):
    write_config(exo_settings, text)
    with pytest.raises(exo.ConfigError, match=error):
        exo.load_tenants(settings.exchange_online_config)


# --- sign-in -----------------------------------------------------------------------------------------------------------

def test_token_with_secret_is_cached():
    graph = FakeGraph()
    now = [1000.0]
    client = exo.GraphClient(tenant(), graph, clock=lambda: now[0])
    assert client.token() == 'token-123'
    method, url, data, headers = graph.requests[0]
    assert (method, url) == ('POST', f'{exo.LOGIN_URL}/{TENANT_ID}/oauth2/v2.0/token')
    form = urllib.parse.parse_qs(data.decode())
    assert form == {'client_id': [CLIENT_ID], 'scope': ['https://graph.microsoft.com/.default'],
                    'grant_type': ['client_credentials'], 'client_secret': ['s3cr3t']}
    client.token()
    assert graph.tokens == 1
    now[0] += 3600
    client.token()
    assert graph.tokens == 2


def test_token_error_names_the_reason_without_secrets():
    client = exo.GraphClient(tenant(), FakeGraph(token_status=401))
    with pytest.raises(exo.GraphError) as e:
        client.token()
    text = str(e.value) + exo._hint(e.value)
    assert 'AADSTS7000215: Invalid client secret provided.' in text and 'Trace ID' not in text
    assert 'use its value, not its id' in text and 's3cr3t' not in text


def _make_cert(tmp_path, pfx_password=None):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'mlp-test')])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(NOW - timedelta(days=1)).not_valid_after(NOW + timedelta(days=365))
            .sign(key, hashes.SHA256()))
    pem = tmp_path / 'app.pem'
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    pfx = tmp_path / 'app.pfx'
    pfx.write_bytes(pkcs12.serialize_key_and_certificates(
        b'mlp', key, cert, None, serialization.BestAvailableEncryption(pfx_password.encode())
        if pfx_password else serialization.NoEncryption()))
    return key, cert, pem, pfx


def _b64d(part):
    return base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))


@pytest.mark.parametrize('kind', ['pem', 'pfx'])
def test_token_with_certificate_sends_a_signed_assertion(exo_settings, kind):
    import hashlib
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key, cert, pem, pfx = _make_cert(exo_settings, pfx_password='pfx-pass' if kind == 'pfx' else None)
    t = tenant(client_secret='', certificate_file=str(pem if kind == 'pem' else pfx),
               certificate_password='pfx-pass' if kind == 'pfx' else '')
    graph = FakeGraph()
    exo.GraphClient(t, graph, clock=lambda: 1765000000.0).token()
    form = urllib.parse.parse_qs(graph.requests[0][2].decode())
    assert 'client_secret' not in form
    assert form['client_assertion_type'] == ['urn:ietf:params:oauth:client-assertion-type:jwt-bearer']
    h, c, s = form['client_assertion'][0].split('.')
    header, claims = json.loads(_b64d(h)), json.loads(_b64d(c))
    der = cert.public_bytes(serialization.Encoding.DER)
    assert header['alg'] == 'PS256' and header['typ'] == 'JWT' and set(header) == {'alg', 'typ', 'x5t#S256'}
    assert _b64d(header['x5t#S256']) == hashlib.sha256(der).digest()
    assert claims['aud'] == f'https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token'
    assert claims['iss'] == claims['sub'] == CLIENT_ID
    assert claims['nbf'] == claims['iat'] == 1765000000 and claims['exp'] == 1765000600 and claims['jti']
    key.public_key().verify(_b64d(s), f'{h}.{c}'.encode(),
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                            hashes.SHA256())


def test_certificate_with_wrong_password_is_a_config_error(exo_settings):
    _key, _cert, _pem, pfx = _make_cert(exo_settings, pfx_password='right')
    t = tenant(client_secret='', certificate_file=str(pfx), certificate_password='wrong')
    with pytest.raises(exo.ConfigError, match='cannot load the certificate'):
        exo.GraphClient(t, FakeGraph()).token()


# --- reading -----------------------------------------------------------------------------------------------------------

def test_traces_follows_next_links_and_filters_by_time():
    rows = [rec(f't{i}', f'u{i}@example.org', at=f'2026-12-14T11:{i:02d}:00Z') for i in range(5)]
    graph = FakeGraph(rows, page_size=2)
    client = exo.GraphClient(tenant(), graph)
    got = client.traces(datetime(2026, 12, 14, 11, 1, tzinfo=UTC), NOW)
    assert [r['id'] for r in got] == ['t1', 't2', 't3', 't4']
    calls = graph.trace_calls()
    assert len(calls) == 2 and client.requests == 2
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0]).query)
    assert q['$filter'] == ['receivedDateTime ge 2026-12-14T11:01:00Z and receivedDateTime le 2026-12-14T12:00:00Z']
    assert q['$top'] == ['5000']


def test_details_url_quotes_the_recipient():
    graph = FakeGraph(details={"o'neil+x@example.org": [{'event': 'Fail'}]})
    assert exo.GraphClient(tenant(), graph).details('t-1', "o'neil+x@example.org") == [{'event': 'Fail'}]
    url = graph.requests[-1][1]
    assert url.endswith("/messageTraces/t-1/getDetailsByRecipient(recipientAddress='o%27%27neil%2Bx@example.org')")


def test_windows_first_run_overlap_pending_and_ten_day_pieces():
    overlap, initial = timedelta(minutes=60), timedelta(days=1)
    end = NOW - exo.END_MARGIN
    assert exo.windows({}, NOW, overlap, initial) == [(end - initial, end)]
    last = NOW - timedelta(minutes=10)
    assert exo.windows({'last_end': exo._iso(last)}, NOW, overlap, initial) == [(last - overlap, end)]
    pending = NOW - timedelta(hours=20)
    st = {'last_end': exo._iso(last), 'traces': {'x': {'t': exo._iso(pending), 'p': True},
                                                   'old': {'t': exo._iso(NOW - timedelta(days=5)), 'p': True}}}
    assert exo.windows(st, NOW, overlap, initial)[0][0] == pending
    pieces = exo.windows({}, NOW, overlap, timedelta(days=95))
    assert len(pieces) == 9 and all(b - a <= exo.MAX_WINDOW for a, b in pieces)
    assert pieces[0][0] > NOW - exo.RETENTION and pieces[-1][1] == end


# --- documents ---------------------------------------------------------------------------------------------------------

def test_build_message_maps_records_to_a_document():
    rows = [rec('t-1', 'bob@example.org', toIP='192.0.2.20'),
            rec('t-1', 'carol@example.org', status='Failed', at='2026-12-14T11:30:05Z')]
    events = {'carol@example.org': [
        {'dateTime': '2026-12-14T11:30:01Z', 'event': 'Receive', 'action': '', 'description': 'Message received by: X'},
        {'dateTime': '2026-12-14T11:30:04Z', 'event': 'Fail', 'action': 'Drop',
         'description': 'Reason: [{LED=550 5.1.10 RESOLVER.ADR.RecipientNotFound; Recipient not found}]'}]}
    reasons = {'carol@example.org': exo.failure_reason(events['carol@example.org'])}
    (doc,) = exo.documents([exo.build_message(tenant(), 't-1', rows, events, reasons)])
    assert doc['id'] == 'tenant-a:t-1' and doc['host'] == 'tenant-a' and doc['queue_id'] == 't-1'
    assert doc['service'] == 'exchange-online'
    assert (doc['mail_from'], doc['subject'], doc['message_id']) == ('alice@example.com', 'Quarterly report',
                                                                     '<t-1@example.com>')
    assert doc['size'] == 20.0 and doc['client'] == {'host': 'unknown', 'ip': '192.0.2.10'}
    assert doc['timestamp'] == datetime(2026, 12, 14, 11, 30, tzinfo=UTC)
    assert doc['multiple'] is True and doc['status']['code'] == 'bounced'
    by_to = {r['to']: r for r in doc['recipients']}
    assert by_to['bob@example.org']['status']['code'] == 'sent'
    assert by_to['bob@example.org']['relay']['ip'] == '192.0.2.20'
    carol = by_to['carol@example.org']
    assert carol['status']['code'] == 'bounced' and 'RecipientNotFound' in carol['status']['message']
    assert carol['dsn'] == '5.1.10'
    msgs = [line['message'] for line in doc['lines']]
    assert msgs[0].startswith('Delivered: alice@example.com -> bob@example.org (from 192.0.2.10, to 192.0.2.20, 20480')
    assert 'carol@example.org: Fail (Drop): Reason: [{LED=550 5.1.10' in msgs[-2]
    assert [line['timestamp'] for line in doc['lines']] == sorted(line['timestamp'] for line in doc['lines'])


@pytest.mark.parametrize('status, code', [
    ('Delivered', 'sent'), ('Expanded', 'sent'), ('Failed', 'bounced'), ('Pending', 'deferred'),
    ('Quarantined', 'reject'), ('FilteredAsSpam', 'reject'), ('GettingStatus', 'unknown'), ('Recalled', 'unknown'),
    ('unknownFutureValue', 'unknown'), ('', 'unknown'),
])
def test_status_mapping(status, code):
    (doc,) = exo.documents([exo.build_message(tenant(), 't', [rec('t', 'bob@example.org', status=status)])])
    assert doc['status']['code'] == code
    assert 'Exchange Online' in doc['recipients'][0]['status']['message']


def test_missing_fields_are_tolerated():
    row = {'id': 't', 'receivedDateTime': '2026-12-14T11:00:00Z', 'recipientAddress': 'bob@example.org'}
    (doc,) = exo.documents([exo.build_message(tenant(), 't', [row])])
    assert doc['mail_from'] == '' and doc['client']['ip'] == '' and doc['status']['code'] == 'unknown'
    assert exo.build_message(tenant(), 't', [{'id': 't'}]) is None


def test_hidden_recipients_and_ignored_domains_apply(monkeypatch):
    monkeypatch.setattr(settings, 'hidden_recipients', ['archive@example.org'])
    rows = [rec('t', 'bob@example.org'), rec('t', 'archive@example.org', status='Failed')]
    (doc,) = exo.documents([exo.build_message(tenant(), 't', rows)])
    assert doc['status']['code'] == 'sent' and doc['multiple'] is False
    hidden = {r['to']: r.get('hidden') for r in doc['recipients']}
    assert hidden['archive@example.org'] is True and not hidden['bob@example.org']


# --- import run --------------------------------------------------------------------------------------------------------

async def run(graph, saver, now=NOW, clock=lambda: 0.0):
    return await exo.run_import(saver, now=now, transport=graph, clock=clock)


@pytest.mark.asyncio
async def test_run_import_saves_documents_and_state(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    rows = [rec('t-1', 'bob@example.org'), rec('t-1', 'carol@example.org', status='Failed'),
            rec('t-2', 'dave@example.org', status='Pending', at='2026-12-14T11:40:00Z')]
    graph = FakeGraph(rows, details={'carol@example.org': [{'event': 'Fail', 'description': 'Recipient not found'}]})
    saver = Saver()
    (res,) = await run(graph, saver)
    assert (res.records, res.documents, res.details, res.error) == (3, 2, 1, '')
    docs = saver.by_id()
    assert set(docs) == {'tenant-a:t-1', 'tenant-a:t-2'} and docs['tenant-a:t-2']['status']['code'] == 'deferred'
    state = json.loads((exo_settings / 'state.json').read_text())
    st = state['tenants']['tenant-a']
    assert st['last_end'] == exo._iso(NOW - exo.END_MARGIN)
    assert st['traces']['t-1']['d'] is True and st['traces']['t-1']['p'] is False and st['traces']['t-2']['p'] is True
    text = (exo_settings / 'state.json').read_text()
    assert 's3cr3t' not in text and 'token-123' not in text and 'Quarterly' not in text and 'bob@' not in text


@pytest.mark.asyncio
async def test_unchanged_traces_are_not_saved_again_and_changes_are(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    rows = [rec('t-1', 'bob@example.org', status='Pending')]
    graph = FakeGraph(rows)
    await run(graph, Saver())
    later = NOW + timedelta(minutes=6)
    saver = Saver()
    (res,) = await run(graph, saver, now=later)
    assert saver.docs == [] and res.unchanged == 1
    graph.rows = [rec('t-1', 'bob@example.org', status='Delivered')]
    saver = Saver()
    (res,) = await run(graph, saver, now=later + timedelta(minutes=6))
    assert [d['status']['code'] for d in saver.docs] == ['sent']


@pytest.mark.asyncio
async def test_interval_is_respected(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    graph = FakeGraph([rec('t-1', 'bob@example.org')])
    await run(graph, Saver())
    calls = len(graph.requests)
    assert await run(graph, Saver(), now=NOW + timedelta(minutes=2)) == []
    assert len(graph.requests) == calls
    assert await run(graph, Saver(), now=NOW + timedelta(minutes=5))


@pytest.mark.asyncio
async def test_kill_switch_and_missing_config(exo_settings, monkeypatch):
    write_config(exo_settings, SECRET_TENANT)
    graph = FakeGraph([rec('t-1', 'bob@example.org')])
    monkeypatch.setattr(settings, 'import_exchange_online', False)
    assert await run(graph, Saver()) == [] and graph.requests == []
    monkeypatch.setattr(settings, 'import_exchange_online', True)
    monkeypatch.setattr(settings, 'exchange_online_config', str(exo_settings / 'missing.toml'))
    assert await run(graph, Saver()) == [] and graph.requests == []


@pytest.mark.asyncio
async def test_disabled_tenant_is_skipped(exo_settings):
    write_config(exo_settings, SECRET_TENANT + 'enabled = false\n')
    graph = FakeGraph([rec('t-1', 'bob@example.org')])
    assert await run(graph, Saver()) == [] and graph.requests == []


@pytest.mark.asyncio
async def test_errors_keep_the_position_and_other_tenants_run(exo_settings):
    write_config(exo_settings, SECRET_TENANT + SECRET_TENANT.replace('tenant-a', 'tenant-b'))
    graph = FakeGraph([rec('t-1', 'bob@example.org')], trace_status=403)
    saver = Saver()
    results = await run(graph, saver)
    assert [r.name for r in results] == ['tenant-a', 'tenant-b']
    assert all('ExchangeMessageTrace.Read.All' in r.error for r in results)
    st = json.loads((exo_settings / 'state.json').read_text())['tenants']
    assert 'last_end' not in st['tenant-a'] and saver.docs == []


@pytest.mark.asyncio
async def test_throttling_and_failed_save_do_not_advance(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    graph = FakeGraph([rec('t-1', 'bob@example.org')], trace_status=429)
    (res,) = await run(graph, Saver())
    assert '429' in res.error
    graph.trace_status = 200
    (res,) = await run(graph, Saver(errors=1), now=NOW + timedelta(minutes=6))
    assert 'could not be saved' in res.error
    st = json.loads((exo_settings / 'state.json').read_text())['tenants']['tenant-a']
    assert 'last_end' not in st and not st.get('traces')


@pytest.mark.asyncio
async def test_detail_budget_postpones_and_reads_later(exo_settings, monkeypatch):
    write_config(exo_settings, SECRET_TENANT)
    monkeypatch.setattr(settings, 'exchange_online_max_details', 1)
    rows = [rec('t-1', 'bob@example.org', status='Failed', at='2026-12-14T11:20:00Z'),
            rec('t-2', 'carol@example.org', status='Failed', at='2026-12-14T11:30:00Z')]
    graph = FakeGraph(rows, details={'bob@example.org': [{'event': 'Fail', 'description': 'no mailbox b'}],
                                     'carol@example.org': [{'event': 'Fail', 'description': 'no mailbox c'}]})
    saver = Saver()
    (res,) = await run(graph, saver)
    assert (res.details, res.details_skipped, res.documents) == (1, 1, 2)
    first = saver.by_id()
    assert 'no mailbox b' in first['tenant-a:t-1']['recipients'][0]['status']['message']
    assert 'no mailbox' not in first['tenant-a:t-2']['recipients'][0]['status']['message']
    # far past the overlap: t-2 is read again for its details only because it still needs them
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(hours=5))
    assert res.details == 1 and list(saver.by_id()) == ['tenant-a:t-2']
    assert 'no mailbox c' in saver.docs[0]['recipients'][0]['status']['message']


@pytest.mark.asyncio
async def test_a_recipient_without_details_does_not_hold_the_tenant_up(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    rows = [rec('t-1', 'odd+tag@example.org', status='Failed', at='2026-12-14T11:20:00Z'),
            rec('t-2', 'carol@example.org', status='Failed', at='2026-12-14T11:30:00Z')]
    graph = FakeGraph(rows, details={'carol@example.org': [{'event': 'Fail', 'description': 'no mailbox c'}]},
                      detail_errors={'odd+tag@example.org'})
    saver = Saver()
    (res,) = await run(graph, saver)
    assert res.error == '' and res.documents == 2 and res.done is True
    assert saver.by_id()['tenant-a:t-1']['status']['code'] == 'bounced'
    st = json.loads((exo_settings / 'state.json').read_text())['tenants']['tenant-a']
    assert st['last_end'] == exo._iso(NOW - exo.END_MARGIN) and st['traces']['t-1']['p'] is False
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(hours=5))
    assert saver.docs == [] and res.details == 0


@pytest.mark.asyncio
async def test_more_failed_recipients_than_the_detail_limit(exo_settings, monkeypatch):
    write_config(exo_settings, SECRET_TENANT)
    monkeypatch.setattr(settings, 'exchange_online_max_details', 2)
    rows = [rec('t-1', f'u{i}@example.org', status='Failed') for i in range(3)]
    saver = Saver()
    (res,) = await run(FakeGraph(rows), saver)
    assert (res.details, res.details_skipped, res.documents) == (2, 0, 1)
    st = json.loads((exo_settings / 'state.json').read_text())['tenants']['tenant-a']
    assert st['traces']['t-1']['d'] is True and st['traces']['t-1']['p'] is False


def test_hash_ignores_fields_that_are_not_used():
    a = [rec('t', 'bob@example.org')]
    b = [rec('t', 'bob@example.org', somethingNew='x')]
    c = [rec('t', 'bob@example.org', status='Failed')]
    assert exo.rows_hash(a) == exo.rows_hash(b) != exo.rows_hash(c)


@pytest.mark.asyncio
async def test_time_budget_stops_between_windows(exo_settings, monkeypatch):
    write_config(exo_settings, SECRET_TENANT)
    monkeypatch.setattr(settings, 'exchange_online_initial_days', 25)
    ticks = iter(range(0, 10000, 50))   # deadline 120: the first window is read, the second one is not
    graph = FakeGraph([rec('t-1', 'bob@example.org')])
    (res,) = await run(graph, Saver(), clock=lambda: float(next(ticks)))
    assert res.done is False
    st = json.loads((exo_settings / 'state.json').read_text())['tenants']['tenant-a']
    assert exo._parse_time(st['last_end']) < NOW - timedelta(days=5)


@pytest.mark.asyncio
async def test_bad_config_imports_nothing(exo_settings, caplog):
    write_config(exo_settings, '[[tenant]]\nname = "x"\n')
    graph = FakeGraph()
    assert await run(graph, Saver()) == [] and graph.requests == []
    assert 'tenant_id' in caplog.text


def test_exotest_prints_records_without_secrets(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    out = []
    graph = FakeGraph([rec('t-1', 'bob@example.org', at=exo._iso(datetime.now(UTC) - timedelta(minutes=30)))])
    assert exo.check(out=out.append, transport=graph) is True
    text = '\n'.join(out)
    assert 'sign-in: OK' in text and '1 record(s), 1 trace id(s)' in text and '"id": "t-1"' in text
    assert 's3cr3t' not in text and 'token-123' not in text
    out.clear()
    assert exo.check('nope', out=out.append, transport=graph) is False and 'No tenant named' in out[0]
