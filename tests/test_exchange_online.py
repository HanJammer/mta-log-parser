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


def test_windows_first_run_overlap_and_ten_day_pieces():
    overlap, initial = timedelta(minutes=60), timedelta(days=1)
    end = NOW - exo.END_MARGIN
    assert exo.windows({}, NOW, overlap, initial) == [(end - initial, end)]
    last = NOW - timedelta(minutes=10)
    assert exo.windows({'last_end': exo._iso(last)}, NOW, overlap, initial) == [(last - overlap, end)]
    # messages not final no longer pin the start of the regular read (2.7.0 read the whole day again and again)
    st = {'last_end': exo._iso(last), 'msgs': {'x': {'t': exo._iso(NOW - timedelta(hours=20)), 'p': True}}}
    assert exo.windows(st, NOW, overlap, initial) == [(last - overlap, end)]
    resume = NOW - timedelta(days=3)
    assert exo.windows({'resume_from': exo._iso(resume)}, NOW, overlap, initial)[0][0] == resume
    pieces = exo.windows({}, NOW, overlap, timedelta(days=95))
    assert len(pieces) == 9 and all(b - a <= exo.MAX_WINDOW for a, b in pieces)
    assert pieces[0][0] > NOW - exo.RETENTION and pieces[-1][1] == end


def test_revisit_windows_are_narrow_merged_spaced_and_capped():
    start = NOW - timedelta(hours=1)
    t1, t2, t3 = NOW - timedelta(hours=5), NOW - timedelta(hours=5) + timedelta(minutes=3), NOW - timedelta(hours=9)
    st = {'msgs': {
        'a': {'t': exo._iso(t1), 'p': True}, 'b': {'t': exo._iso(t2), 'p': True}, 'c': {'t': exo._iso(t3), 'p': True},
        'final': {'t': exo._iso(t1), 'p': False},
        'recent': {'t': exo._iso(NOW - timedelta(minutes=30)), 'p': True},        # still in the regular read
        'old': {'t': exo._iso(NOW - timedelta(days=3)), 'p': True},               # given up
        'checked': {'t': exo._iso(t3), 'p': True, 'r': exo._iso(NOW - timedelta(minutes=10))},
    }}
    spans, keys = exo.revisit_windows(st, NOW, start, timedelta(minutes=30), 10)
    assert spans == [(t3 - exo.REVISIT_BEFORE, t3 + exo.REVISIT_AFTER), (t1 - exo.REVISIT_BEFORE, t2 + exo.REVISIT_AFTER)]
    assert keys == ['c', 'a', 'b']
    spans, keys = exo.revisit_windows(st, NOW, start, timedelta(minutes=30), 1)
    assert len(spans) == 1 and keys == ['c']


# --- documents ---------------------------------------------------------------------------------------------------------

def build(rows, events=None):
    """Documents of trace records the way process_window builds them (one per message)."""
    out = []
    for key, grows in exo.group_rows(rows).items():
        records = exo.merge_records([], grows)
        out.append(exo.build_message(tenant(), key, grows[-1], records, events or {}))
    return exo.documents([m for m in out if m])


def doc_id(row):
    return 'tenant-a:' + exo.queue_id_of(exo.group_key(row))


def test_build_message_maps_records_to_a_document():
    rows = [rec('t-1', 'bob@example.org', toIP='192.0.2.20'),
            rec('t-1', 'carol@example.org', status='Failed', at='2026-12-14T11:30:05Z')]
    events = {'t-1|carol@example.org': [
        {'dateTime': '2026-12-14T11:30:01Z', 'event': 'Receive', 'action': '', 'description': 'Message received by: X'},
        {'dateTime': '2026-12-14T11:30:04Z', 'event': 'Fail', 'action': 'Drop',
         'description': 'Reason: [{LED=550 5.1.10 RESOLVER.ADR.RecipientNotFound; Recipient not found}]'}]}
    (doc,) = build(rows, events)
    assert doc['id'] == doc_id(rows[0]) and doc['host'] == 'tenant-a' and len(doc['queue_id']) == 20
    assert doc['service'] == 'exchange-online'
    assert (doc['mail_from'], doc['subject'], doc['message_id']) == ('alice@example.com', 'Quarterly report',
                                                                     '<t-1@example.com>')
    assert doc['size'] == 20.0 and doc['client'] == {'host': 'unknown', 'ip': '192.0.2.10'}
    assert doc['timestamp'] == datetime(2026, 12, 14, 11, 30, tzinfo=UTC)
    assert doc['multiple'] is True and doc['status']['code'] == 'bounced'
    by_to = {r['to']: r for r in doc['recipients']}
    assert by_to['bob@example.org']['status']['code'] == 'sent' and by_to['bob@example.org']['trace_id'] == 't-1'
    assert by_to['bob@example.org']['relay']['ip'] == '192.0.2.20'
    carol = by_to['carol@example.org']
    assert carol['status']['code'] == 'bounced' and 'RecipientNotFound' in carol['status']['message']
    assert carol['dsn'] == '5.1.10'
    msgs = [line['message'] for line in doc['lines']]
    assert msgs[0].startswith('Delivered: alice@example.com -> bob@example.org (trace id t-1, from 192.0.2.10, '
                              'to 192.0.2.20, 20480')
    assert 'carol@example.org: Fail (Drop): Reason: [{LED=550 5.1.10' in msgs[-2]
    assert [line['timestamp'] for line in doc['lines']] == sorted(line['timestamp'] for line in doc['lines'])


def test_copies_of_one_message_with_different_trace_ids_are_one_document():
    """An incoming message gets a trace id per recipient (or per group of them): still one message."""
    rows = [rec('t-1', 'bob@example.org', messageId='<m1@example.net>', at='2026-12-14T11:30:00Z'),
            rec('t-2', 'carol@example.org', messageId='<M1@example.net>', at='2026-12-14T11:30:04Z',
                status='GettingStatus'),
            rec('t-2', 'dave@example.org', messageId='<m1@example.net>', at='2026-12-14T11:30:04Z'),
            # the same Message-ID from another sender (a redirect, a resend) stays apart
            rec('t-3', 'erin@example.org', messageId='<m1@example.net>', senderAddress='mallory@example.net')]
    docs = build(rows)
    assert len(docs) == 2
    (doc,) = [d for d in docs if d['mail_from'] == 'alice@example.com']
    assert sorted(r['to'] for r in doc['recipients']) == ['bob@example.org', 'carol@example.org', 'dave@example.org']
    assert {r['trace_id'] for r in doc['recipients']} == {'t-1', 't-2'}
    assert doc['status']['code'] == 'unknown' and '3 recipients' in doc['status']['message']
    assert doc_id(rows[0]) == doc_id(rows[1]) != doc_id(rows[3])
    # no Message-ID: the trace id is the message
    assert exo.group_key({'id': 'T-9', 'messageId': ''}) == 't:T-9'


@pytest.mark.parametrize('status, code', [
    ('Delivered', 'sent'), ('Expanded', 'sent'), ('Failed', 'bounced'), ('Pending', 'deferred'),
    ('Quarantined', 'quarantined'), ('FilteredAsSpam', 'reject'), ('GettingStatus', 'unknown'),
    ('Resolved', 'sent'), ('Recalled', 'unknown'), ('unknownFutureValue', 'unknown'), ('', 'unknown'),
])
def test_status_mapping(status, code):
    (doc,) = build([rec('t', 'bob@example.org', status=status)])
    assert doc['status']['code'] == code
    assert 'Exchange Online' in doc['recipients'][0]['status']['message']


def test_a_group_resolved_to_its_members_is_not_unknown():
    """Seen in the field: the row of a group (Resolved) made every mail to the group "unknown" and read again."""
    (doc,) = build([rec('t', 'team@example.org', status='Resolved'), rec('t', 'bob@example.org'),
                    rec('t', 'carol@example.org')])
    assert doc['status']['code'] == 'sent'
    assert exo.is_final('Resolved') and exo.is_final('unknownFutureValue') and not exo.is_final('GettingStatus')


def test_graph_is_asked_for_the_late_enum_members():
    """Without the Prefer header Graph answers Resolved / Recalled as unknownFutureValue."""
    seen = []

    def transport(method, url, data, headers):
        seen.append(headers)
        return exo.Response(200, {}, b'{"value": []}')
    client = exo.GraphClient.__new__(exo.GraphClient)
    client.transport, client._token, client.requests = transport, 'tok', 0
    client.token = lambda: 'tok'
    client.get('https://graph.microsoft.com/v1.0/admin/exchange/tracing/messageTraces')
    assert seen[0]['Prefer'] == 'include-unknown-enum-members'


def test_quarantine_outranks_delivery_but_not_a_failure():
    (doc,) = build([rec('t', 'bob@example.org'), rec('t', 'carol@example.org', status='Quarantined')])
    assert doc['status']['code'] == 'quarantined'
    (doc,) = build([rec('t', 'bob@example.org', status='Failed'), rec('t', 'carol@example.org', status='Quarantined')])
    assert doc['status']['code'] == 'bounced'


def test_missing_fields_are_tolerated():
    row = {'id': 't', 'receivedDateTime': '2026-12-14T11:00:00Z', 'recipientAddress': 'bob@example.org'}
    (doc,) = build([row])
    assert doc['mail_from'] == '' and doc['client']['ip'] == '' and doc['status']['code'] == 'unknown'
    assert build([{'id': 't'}]) == [] and build([{'receivedDateTime': '2026-12-14T11:00:00Z'}]) == []


def test_hidden_recipients_and_ignored_domains_apply(monkeypatch):
    monkeypatch.setattr(settings, 'hidden_recipients', ['archive@example.org'])
    (doc,) = build([rec('t', 'bob@example.org'), rec('t', 'archive@example.org', status='Failed')])
    assert doc['status']['code'] == 'sent' and doc['multiple'] is False
    hidden = {r['to']: r.get('hidden') for r in doc['recipients']}
    assert hidden['archive@example.org'] is True and not hidden['bob@example.org']


# --- import run --------------------------------------------------------------------------------------------------------

async def run(graph, saver, now=NOW, clock=lambda: 0.0, purge=None):
    return await exo.run_import(saver, now=now, transport=graph, clock=clock, purge=purge, sleep=lambda s: None)


def tenant_state(path):
    return json.loads((path / 'state.json').read_text())['tenants']['tenant-a']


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
    assert set(docs) == {doc_id(rows[0]), doc_id(rows[2])} and docs[doc_id(rows[2])]['status']['code'] == 'deferred'
    state = json.loads((exo_settings / 'state.json').read_text())
    assert state['version'] == exo.STATE_VERSION
    st = state['tenants']['tenant-a']
    assert st['last_end'] == exo._iso(NOW - exo.END_MARGIN)
    m1, m2 = st['msgs'][exo.group_key(rows[0])], st['msgs'][exo.group_key(rows[2])]
    assert m1['p'] is False and list(m1['ev']) == ['t-1|carol@example.org'] and m2['p'] is True
    text = (exo_settings / 'state.json').read_text()
    assert 's3cr3t' not in text and 'token-123' not in text and 'Quarterly' not in text


@pytest.mark.asyncio
async def test_recipients_read_in_different_runs_stay_in_one_document(exo_settings):
    """The records of a message can straddle two windows: the document always has all its recipients."""
    write_config(exo_settings, SECRET_TENANT)
    first = rec('t-1', 'bob@example.org', messageId='<m1@example.net>', at='2026-12-14T11:57:30Z')
    graph = FakeGraph([first])
    await run(graph, Saver())
    graph.rows.append(rec('t-2', 'carol@example.org', messageId='<m1@example.net>', at='2026-12-14T11:58:30Z'))
    saver = Saver()
    await run(graph, saver, now=NOW + timedelta(minutes=6))
    (doc,) = saver.docs
    assert doc['id'] == doc_id(first) and sorted(r['to'] for r in doc['recipients']) == ['bob@example.org',
                                                                                         'carol@example.org']


@pytest.mark.asyncio
async def test_unchanged_messages_are_not_saved_again_and_changes_are(exo_settings):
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
async def test_late_statuses_are_read_again_in_narrow_windows(exo_settings):
    """A message still "getting status" after the regular read moved on is read again, not the whole day."""
    write_config(exo_settings, SECRET_TENANT)
    early = rec('t-1', 'bob@example.org', status='GettingStatus', at='2026-12-14T08:00:00Z')
    other = rec('t-2', 'carol@example.org', at='2026-12-14T09:00:00Z')
    graph = FakeGraph([early, other], page_size=50)
    await run(graph, Saver())
    graph.rows[0] = dict(early, status='Delivered')
    later = NOW + timedelta(hours=3)
    graph.requests.clear()
    saver = Saver()
    (res,) = await run(graph, saver, now=later)
    assert res.revisited == 1 and [d['status']['code'] for d in saver.docs] == ['sent']
    starts = sorted(u.split('ge%20')[1].split('%20')[0] for u in graph.trace_calls())
    # the regular read (from the last end minus the overlap) and one narrow window around 08:00
    assert starts == ['2026-12-14T07%3A59%3A00Z', '2026-12-14T10%3A58%3A00Z']
    st = tenant_state(exo_settings)
    assert st['msgs'][exo.group_key(early)]['p'] is False
    # a final message is never read again; one not final is, at most every EXCHANGE_ONLINE_REVISIT_MINUTES
    graph.requests.clear()
    await run(graph, Saver(), now=later + timedelta(minutes=6))
    assert len(graph.trace_calls()) == 1


@pytest.mark.asyncio
async def test_one_passing_error_is_tried_again(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    graph = FakeGraph([rec('t-1', 'bob@example.org')])
    answers = iter([exo.Response(401, {}, b''), exo.Response(500, {}, b'{"error":{"code":"InternalServerError",'
                                                                       b'"message":"|System.Exception|Query failed"}}')])
    first = {'n': 0}

    def flaky(method, url, data, headers):
        if exo.TRACES_PATH in url and first['n'] < 1:
            first['n'] += 1
            graph.requests.append((method, url, data, headers))
            return next(answers)
        return graph(method, url, data, headers)

    saver = Saver()
    (res,) = await run(flaky, saver)
    assert res.error == '' and len(saver.docs) == 1 and graph.tokens == 2      # a new token after the 401
    # twice in a row: an error of this run, the position is kept
    write_config(exo_settings, SECRET_TENANT.replace('tenant-a', 'tenant-b'))
    graph.trace_status = 500
    (res,) = await run(graph, Saver(), now=NOW + timedelta(minutes=6))
    assert 'HTTP 500' in res.error


@pytest.mark.asyncio
async def test_documents_of_2_7_0_are_replaced(exo_settings):
    # tenant-a was read by 2.7.0, tenant-b is disabled (2.7.0 forgot its state, its documents are still there)
    write_config(exo_settings, SECRET_TENANT + SECRET_TENANT.replace('tenant-a', 'tenant-b') + 'enabled = false\n')
    old_end = NOW - timedelta(hours=1)
    (exo_settings / 'state.json').write_text(json.dumps({'tenants': {'tenant-a': {
        'last_end': exo._iso(old_end), 'traces': {'t-1': {'t': '2026-12-14T09:00:00Z', 'h': 'x', 'd': True}}}}}))
    calls = []

    async def purge(host, delete):
        calls.append((host, delete))
        return None if delete else NOW - timedelta(hours=6)

    graph = FakeGraph([rec('t-1', 'bob@example.org', at='2026-12-14T07:00:00Z')], page_size=50)
    saver = Saver()
    await run(graph, saver, purge=purge)
    assert calls == [('tenant-a', False), ('tenant-a', True), ('tenant-b', True)] and len(saver.docs) == 1
    state = json.loads((exo_settings / 'state.json').read_text())
    assert state['version'] == exo.STATE_VERSION and 'traces' not in state['tenants']['tenant-a']
    assert 'purged' not in state
    await run(graph, Saver(), now=NOW + timedelta(minutes=6), purge=purge)
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_an_interrupted_purge_goes_on_without_losing_the_start(exo_settings):
    write_config(exo_settings, SECRET_TENANT + SECRET_TENANT.replace('tenant-a', 'tenant-b'))
    last = exo._iso(NOW - timedelta(hours=1))
    (exo_settings / 'state.json').write_text(json.dumps({'tenants': {
        'tenant-a': {'last_end': last}, 'tenant-b': {'last_end': last}}}))
    oldest = NOW - timedelta(hours=30)
    deleted = []

    async def crashing(host, delete):
        if delete and host == 'tenant-a' and not deleted:
            deleted.append(host)          # the documents are gone, then the run dies
            raise RuntimeError('connection lost')
        if delete:
            deleted.append(host)
            return None
        return None if host in deleted else oldest

    with pytest.raises(RuntimeError):
        await run(FakeGraph(), Saver(), purge=crashing)
    graph = FakeGraph([rec('t-1', 'bob@example.org', at='2026-12-13T07:00:00Z')], page_size=50)
    saver = Saver()
    await run(graph, saver, now=NOW + timedelta(minutes=6), purge=crashing)
    starts = sorted(u.split('ge%20')[1].split('%20')[0] for u in graph.trace_calls())
    # both tenants read again from the oldest 2.7.0 entry, although tenant-a's documents were already deleted
    assert starts == ['2026-12-13T06%3A00%3A00Z', '2026-12-13T06%3A00%3A00Z'] and len(saver.docs) == 2
    assert deleted == ['tenant-a', 'tenant-a', 'tenant-b']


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
    assert 'last_end' not in tenant_state(exo_settings) and saver.docs == []


@pytest.mark.asyncio
async def test_throttling_and_failed_save_do_not_advance(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    graph = FakeGraph([rec('t-1', 'bob@example.org')], trace_status=429)
    (res,) = await run(graph, Saver())
    assert '429' in res.error
    graph.trace_status = 200
    (res,) = await run(graph, Saver(errors=1), now=NOW + timedelta(minutes=6))
    assert 'could not be saved' in res.error
    st = tenant_state(exo_settings)
    assert 'last_end' not in st and not st.get('msgs')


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
    assert 'no mailbox b' in first[doc_id(rows[0])]['recipients'][0]['status']['message']
    assert 'no mailbox' not in first[doc_id(rows[1])]['recipients'][0]['status']['message']
    # far past the overlap: t-2 is read again for its details only because it still needs them
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(hours=5))
    assert res.details == 1 and list(saver.by_id()) == [doc_id(rows[1])]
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
    assert saver.by_id()[doc_id(rows[0])]['status']['code'] == 'bounced'
    st = tenant_state(exo_settings)
    assert st['last_end'] == exo._iso(NOW - exo.END_MARGIN) and st['msgs'][exo.group_key(rows[0])]['p'] is False
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(hours=5))
    assert saver.docs == [] and res.details == 0


@pytest.mark.asyncio
async def test_more_failed_recipients_than_the_detail_limit(exo_settings, monkeypatch):
    write_config(exo_settings, SECRET_TENANT)
    monkeypatch.setattr(settings, 'exchange_online_max_details', 2)
    rows = [rec('t-1', f'u{i}@example.org', status='Failed') for i in range(3)]
    graph = FakeGraph(rows)
    saver = Saver()
    (res,) = await run(graph, saver)
    assert (res.details, res.details_skipped, res.documents) == (2, 1, 1)
    assert tenant_state(exo_settings)['msgs'][exo.group_key(rows[0])]['p'] is True
    # the next run reads the rest and keeps what it read before
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(minutes=6))
    assert res.details == 1 and len(saver.docs) == 1
    assert tenant_state(exo_settings)['msgs'][exo.group_key(rows[0])]['p'] is False


def test_hash_ignores_fields_that_are_not_used():
    a = exo.merge_records([], [rec('t', 'bob@example.org')])
    b = exo.merge_records([], [rec('t', 'bob@example.org', somethingNew='x')])
    c = exo.merge_records([], [rec('t', 'bob@example.org', status='Failed')])
    assert exo.records_hash(a, {}) == exo.records_hash(b, {}) != exo.records_hash(c, {})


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
