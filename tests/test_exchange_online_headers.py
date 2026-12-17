"""
Exchange Online message headers (``headers = true``, Mail.ReadBasic.All) against a fake Microsoft Graph: the request,
the choice of mailbox, retries, budget, errors, state and documents that stay complete when they are rebuilt.
"""
import json
import urllib.parse
from datetime import timedelta

import pytest

from mlp import exchange_online as exo
from mlp import settings

from exo_fake import NOW, SECRET_TENANT, FakeGraph, Saver, rec, write_config

HEADERS_TENANT = SECRET_TENANT + 'headers = true\n'

HEADERS = [
    {'name': 'Received', 'value': 'from AM6P1.prod.example.net (2001:db8:20b::3) by AM0P1.prod.example.net with '
                                  'HTTPS; Mon, 14 Dec 2026 11:30:04 +0000'},
    {'name': 'Received', 'value': 'from mail.example.com (192.0.2.10) by AM6P1.prod.example.net (192.0.2.20) with '
                                  'Microsoft SMTP Server (version=TLS1_3, cipher=TLS_AES_256_GCM_SHA384) id 15.20.1.2;'
                                  ' Mon, 14 Dec 2026 11:30:01 +0000'},
    {'name': 'Authentication-Results', 'value': 'spf=pass (sender IP is 192.0.2.10) smtp.mailfrom=example.com; '
                                                'dkim=pass (signature was verified) header.d=example.com;dmarc=pass '
                                                'action=none header.from=example.com;compauth=pass reason=100'},
    {'name': 'X-MS-Exchange-Organization-SCL', 'value': '1'},
    {'name': 'X-Microsoft-Antispam', 'value': 'BCL:0;'},
    {'name': 'Subject', 'value': 'Quarterly report'},
    {'name': 'Thread-Topic', 'value': 'Quarterly report'},
]


class MailGraph(FakeGraph):
    """FakeGraph that also answers ``/users/<mailbox>/messages`` from ``mailboxes`` (address -> message id ->
    headers); ``mailbox_status`` gives an error status per mailbox."""

    def __init__(self, *a, mailboxes=None, mailbox_status=None, **kw):
        super().__init__(*a, **kw)
        self.mailboxes = mailboxes or {}
        self.mailbox_status = mailbox_status or {}

    def __call__(self, method, url, data, headers):
        if '/v1.0/users/' not in url:
            return super().__call__(method, url, data, headers)
        self.requests.append((method, url, data, headers))
        assert headers['Authorization'] == 'Bearer token-123'
        parts = urllib.parse.urlsplit(url)
        mailbox = urllib.parse.unquote(parts.path.split('/users/')[1].split('/')[0])
        q = urllib.parse.parse_qs(parts.query)
        status = self.mailbox_status.get(mailbox)
        if status:
            code = {403: 'ErrorAccessDenied', 404: 'ErrorInvalidUser', 429: 'TooManyRequests'}.get(status, 'Error')
            return exo.Response(status, {}, json.dumps({'error': {'code': code, 'message': 'x'}}).encode())
        flt = q['$filter'][0]
        assert flt.startswith("internetMessageId eq '") and flt.endswith("'")
        mid = flt[len("internetMessageId eq '"):-1].replace("''", "'")
        found = (self.mailboxes.get(mailbox) or {}).get(mid)
        value = [{'internetMessageId': mid, 'internetMessageHeaders': hs} for hs in ([found] if found else [])]
        return exo.Response(200, {}, json.dumps({'value': value}).encode())

    def header_calls(self):
        return [u for m, u, d, h in self.requests if '/v1.0/users/' in u]


@pytest.fixture(autouse=True)
def exo_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'import_exchange_online', True)
    monkeypatch.setattr(settings, 'exchange_online_config', str(tmp_path / 'tenants.toml'))
    monkeypatch.setattr(settings, 'exchange_online_state', str(tmp_path / 'state.json'))
    monkeypatch.setattr(settings, 'exchange_online_interval', 5)
    monkeypatch.setattr(settings, 'exchange_online_overlap_minutes', 60)
    monkeypatch.setattr(settings, 'exchange_online_initial_days', 1)
    monkeypatch.setattr(settings, 'exchange_online_max_details', 20)
    monkeypatch.setattr(settings, 'exchange_online_max_headers', 20)
    monkeypatch.setattr(settings, 'exchange_online_run_seconds', 120)
    monkeypatch.setattr(settings, 'hidden_recipients', [])
    monkeypatch.setattr(settings, 'ignore_domains', [])
    write_config(tmp_path, HEADERS_TENANT)
    return tmp_path


async def run(graph, saver=None, now=NOW):
    return await exo.run_import(saver or Saver(), now=now, transport=graph, clock=lambda: 0.0,
                                sleep=lambda s: None)


def incoming(tid='t-1', to='bob@example.net', **kw):
    """A message from outside (alice@example.com) delivered to a mailbox of the tenant (no toIP)."""
    return rec(tid, to, **kw)


def state_of(path, row):
    st = json.loads((path / 'state.json').read_text())['tenants']['tenant-a']
    return st['msgs'][exo.group_key(row)]


# --- configuration and request -----------------------------------------------------------------------------------------

def test_headers_option(exo_settings):
    (t,) = exo.load_tenants(settings.exchange_online_config)
    assert t.headers is True
    write_config(exo_settings, SECRET_TENANT)
    assert exo.load_tenants(settings.exchange_online_config)[0].headers is False
    write_config(exo_settings, SECRET_TENANT + 'headers = "yes"\n')
    with pytest.raises(exo.ConfigError, match='"headers" must be true or false'):
        exo.load_tenants(settings.exchange_online_config)


def test_request_filters_by_message_id_and_never_asks_for_the_body():
    graph = MailGraph(mailboxes={"o'neil+x@example.net": {"<a'b+c&d#e@example.com>": HEADERS}})
    client = exo.GraphClient(exo.load_tenants(settings.exchange_online_config)[0], graph)
    found = client.message_headers("o'neil+x@example.net", "a'b+c&d#e@example.com")    # brackets added
    assert ('Received', HEADERS[0]['value']) in found
    (url,) = graph.header_calls()
    assert url.startswith(exo.GRAPH_URL + '/v1.0/users/o%27neil%2Bx@example.net/messages?')
    query = url.split('?', 1)[1]
    assert '+' not in query and '&d' not in query.replace('&%24', '') and '#' not in query
    q = urllib.parse.parse_qs(query)
    assert q['$filter'] == ["internetMessageId eq '<a''b+c&d#e@example.com>'"]
    select = q['$select'][0].split(',')
    assert 'internetMessageHeaders' in select and not {'body', 'bodyPreview', 'uniqueBody'} & set(select)
    assert '$orderby' not in q
    assert client.message_headers('carol@example.net', '<x@example.com>') is None


def test_the_copy_with_the_most_received_headers_wins():
    def answer(method, url, data, headers):
        if url.startswith(exo.LOGIN_URL):
            return exo.Response(200, {}, b'{"access_token": "t", "expires_in": 3599}')
        return exo.Response(200, {}, json.dumps({'value': [
            {'internetMessageHeaders': [{'name': 'From', 'value': 'a'}]},
            {'internetMessageHeaders': HEADERS}]}).encode())
    client = exo.GraphClient(exo.load_tenants(settings.exchange_online_config)[0], answer)
    assert len(client.message_headers('bob@example.net', '<m@example.com>')) == len(HEADERS)


def test_mailbox_candidates():
    head = rec('t-1', 'x')
    inside = [exo.compact(incoming(to='bob@example.net')), exo.compact(incoming(to='carol@example.net'))]
    # incoming from outside: the recipients inside, not the (external) sender
    assert exo.header_candidates(head, inside) == ['bob@example.net', 'carol@example.net']
    # outgoing (a receiving IP): the sender's Sent Items
    out = [exo.compact(rec('t-1', 'dave@example.org', toIP='198.51.100.25'))]
    assert exo.header_candidates(head, out) == ['alice@example.com']
    # internal: the recipient first, then the sender of the same domain
    internal = [exo.compact(rec('t-1', 'erin@example.com'))]
    assert exo.header_candidates(head, internal) == ['erin@example.com', 'alice@example.com']
    # quarantined incoming mail: no mailbox inside, the sender is tried (and turns out external)
    assert exo.header_candidates(head, [exo.compact(rec('t-1', 'bob@example.net', status='Quarantined'))]) == [
        'alice@example.com']


# --- the import ----------------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_headers_become_fields_and_log_lines(exo_settings):
    row = incoming()
    graph = MailGraph([row], mailboxes={'bob@example.net': {row['messageId']: HEADERS}})
    saver = Saver()
    (res,) = await run(graph, saver)
    assert (res.headers, res.headers_found, res.error) == (1, 1, '')
    (doc,) = saver.docs
    assert doc['auth']['spf'] == 'pass' and doc['auth']['dmarc'] == 'pass' and doc['auth']['scl'] == 1
    assert doc['auth']['bcl'] == 0 and doc['auth']['compauth_reason'] == '100'
    assert [h['hop'] for h in doc['hops']] == [1, 2] and doc['hops'][1]['delay'] == 3
    lines = [ln['message'] for ln in doc['lines']]
    assert lines[0].startswith('Delivered: alice@example.com -> bob@example.net')
    assert any(ln.startswith('Header Authentication-Results: spf=pass') for ln in lines)
    assert not any(ln.startswith(('Header Subject', 'Header Thread-Topic')) for ln in lines)
    m = state_of(exo_settings, row)
    assert m['hd']['s'] == 'ok' and m['p'] is False
    assert 'Quarterly' not in (exo_settings / 'state.json').read_text()


@pytest.mark.asyncio
async def test_tenants_without_headers_are_unchanged(exo_settings):
    write_config(exo_settings, SECRET_TENANT)
    row = incoming()
    graph = MailGraph([row], mailboxes={'bob@example.net': {row['messageId']: HEADERS}})
    saver = Saver()
    await run(graph, saver)
    assert graph.header_calls() == [] and 'auth' not in saver.docs[0] and 'hops' not in saver.docs[0]
    m = state_of(exo_settings, row)
    assert 'hd' not in m and m['h'] == exo.records_hash(m['rows'], m['ev'])


@pytest.mark.asyncio
async def test_not_in_the_mailbox_yet_is_tried_again_then_given_up(exo_settings):
    row = incoming()
    graph = MailGraph([row])
    await run(graph)
    assert len(graph.header_calls()) == 1 and state_of(exo_settings, row)['hd']['n'] == 1
    # within HEADER_RETRY: not asked again, the message is not saved again either
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(minutes=6))
    assert len(graph.header_calls()) == 1 and saver.docs == [] and res.unchanged == 1
    # after it: asked again, and found
    graph.mailboxes = {'bob@example.net': {row['messageId']: HEADERS}}
    saver = Saver()
    await run(graph, saver, now=NOW + timedelta(minutes=12))
    assert len(graph.header_calls()) == 2 and saver.docs[0]['auth']['spf'] == 'pass'
    # a message that never shows up is given up after HEADER_ATTEMPTS tries
    other = incoming('t-9', messageId='<gone@example.com>', at='2026-12-14T12:25:00Z')
    graph = MailGraph([other])
    for i in range(exo.HEADER_ATTEMPTS + 2):
        await run(graph, now=NOW + timedelta(minutes=30 + 11 * i))
    assert len(graph.header_calls()) == exo.HEADER_ATTEMPTS
    assert state_of(exo_settings, other)['hd'] == {'s': 'gone'}


@pytest.mark.asyncio
async def test_a_mailbox_that_cannot_be_used_is_skipped_for_the_next_one(exo_settings):
    rows = [incoming(to='bob@example.net'), incoming(to='carol@example.net')]
    graph = MailGraph(rows, mailboxes={'carol@example.net': {rows[0]['messageId']: HEADERS}},
                      mailbox_status={'bob@example.net': 404})
    saver = Saver()
    (res,) = await run(graph, saver)
    assert len(graph.header_calls()) == 2 and res.header_errors == 1 and res.headers_found == 1
    assert saver.docs[0]['auth']['spf'] == 'pass'
    # the panel shows what the errors were
    assert res.headers_no_mailbox == 1 and res.headers_forbidden == 0
    assert res.header_error.startswith('HTTP 404') and 'no such mailbox' in res.header_error


@pytest.mark.asyncio
async def test_external_sender_only_is_given_up_at_once(exo_settings):
    row = rec('t-1', 'bob@example.net', status='Quarantined')
    graph = MailGraph([row], mailbox_status={'alice@example.com': 404})
    await run(graph)
    await run(graph, now=NOW + timedelta(minutes=20))
    assert len(graph.header_calls()) == 1 and state_of(exo_settings, row)['hd']['s'] == 'gone'


@pytest.mark.asyncio
async def test_header_budget_is_separate_and_postpones(exo_settings, monkeypatch):
    monkeypatch.setattr(settings, 'exchange_online_max_headers', 1)
    monkeypatch.setattr(settings, 'exchange_online_max_details', 0)
    rows = [incoming('t-1', messageId='<m1@example.com>'), incoming('t-2', messageId='<m2@example.com>')]
    graph = MailGraph(rows, mailboxes={'bob@example.net': {'<m1@example.com>': HEADERS, '<m2@example.com>': HEADERS}})
    (res,) = await run(graph)
    assert (res.headers, res.headers_skipped) == (1, 1)
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(minutes=6))
    assert res.headers == 1 and len(saver.docs) == 1 and 'auth' in saver.docs[0]
    # a message still waiting for its headers is not saved again in every run
    monkeypatch.setattr(settings, 'exchange_online_max_headers', 0)
    graph.rows.append(incoming('t-3', messageId='<m3@example.com>'))
    await run(graph, now=NOW + timedelta(minutes=12))
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(minutes=18))
    assert saver.docs == [] and res.unchanged == 3 and res.headers_skipped == 1
    # a postponed message is not marked pending (no revisit windows for headers)
    assert all(state_of(exo_settings, r)['p'] is False for r in rows)


@pytest.mark.asyncio
async def test_throttling_stops_the_tenant_and_other_errors_do_not(exo_settings):
    row = incoming()
    graph = MailGraph([row], mailbox_status={'bob@example.net': 429})
    (res,) = await run(graph)
    assert 'mailbox' in res.error and res.documents == 0
    st = json.loads((exo_settings / 'state.json').read_text())['tenants']['tenant-a']
    assert 'last_end' not in st


@pytest.mark.asyncio
async def test_forbidden_gives_a_hint_and_stops_asking_in_this_run(exo_settings, caplog):
    rows = [incoming(f't-{i}', messageId=f'<m{i}@example.com>') for i in range(6)]
    graph = MailGraph(rows, mailbox_status={'bob@example.net': 403})
    saver = Saver()
    (res,) = await run(graph, saver)
    assert res.error == '' and len(saver.docs) == 6
    assert len(graph.header_calls()) == exo.HEADER_FORBIDDEN_STOP and res.headers_skipped == 3
    warnings = [r for r in caplog.records if r.levelname == 'WARNING' and 'no headers' in r.getMessage()]
    assert len(warnings) == 1 and 'Mail.ReadBasic.All' in warnings[0].getMessage()
    # the next run: the refused messages are not saved again (only their header state changes)
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(minutes=6))
    assert saver.docs == [] and res.unchanged == 6
    # nothing was given up: once the consent is granted, the same messages get their headers
    graph.mailbox_status = {}
    graph.mailboxes = {'bob@example.net': {r['messageId']: HEADERS for r in rows}}
    saver = Saver()
    (res,) = await run(graph, saver, now=NOW + timedelta(minutes=12))
    assert res.headers_found == 6 and all(d.get('auth') for d in saver.docs)



@pytest.mark.asyncio
async def test_a_rebuild_keeps_the_header_lines_without_asking_again(exo_settings):
    rows = [incoming(to='bob@example.net'), incoming(to='carol@example.net', status='Pending')]
    graph = MailGraph(rows, mailboxes={'bob@example.net': {rows[0]['messageId']: HEADERS}})
    await run(graph)
    graph.rows[1] = dict(rows[1], status='Delivered')
    saver = Saver()
    await run(graph, saver, now=NOW + timedelta(minutes=6))
    (doc,) = saver.docs
    assert len(graph.header_calls()) == 1 and doc['status']['code'] == 'sent'
    assert any(ln['message'].startswith('Header Received:') for ln in doc['lines']) and doc['auth']['spf'] == 'pass'


@pytest.mark.asyncio
async def test_old_header_lines_leave_the_state_and_a_late_rebuild_reads_them_again(exo_settings):
    row = incoming(at='2026-12-14T09:00:00Z')
    graph = MailGraph([row], mailboxes={'bob@example.net': {row['messageId']: HEADERS}})
    await run(graph)
    assert 'x' in state_of(exo_settings, row)['hd']
    later = NOW + timedelta(minutes=6)
    await run(graph, now=later)
    assert 'x' not in state_of(exo_settings, row)['hd']        # 09:00 is long before the read of 10:58
    # a late record of the message comes in a regular window: the rebuild asks for the headers again
    graph.rows.append(incoming('t-2', to='carol@example.net', messageId=row['messageId'], at='2026-12-14T12:05:00Z'))
    saver = Saver()
    await run(graph, saver, now=later + timedelta(minutes=6))
    (doc,) = saver.docs
    assert len(graph.header_calls()) == 2
    assert any(ln['message'].startswith('Header Received:') for ln in doc['lines'])
    assert 'x' in state_of(exo_settings, row)['hd'] and 'rf' not in state_of(exo_settings, row)['hd']


def test_exotest_tries_one_header_request(exo_settings):
    from datetime import datetime, timezone
    row = incoming(at=exo._iso(datetime.now(timezone.utc) - timedelta(minutes=30)))
    graph = MailGraph([row], mailboxes={'bob@example.net': {row['messageId']: HEADERS}})
    out = []
    assert exo.check(out=out.append, transport=graph) is True
    text = '\n'.join(out)
    assert 'headers: OK, 7 header(s)' in text and '2 hop(s)' in text and 'spf pass' in text
    assert 'Quarterly' not in text.split('headers:')[1]
    out.clear()
    graph.mailbox_status = {'bob@example.net': 403}
    assert exo.check(out=out.append, transport=graph) is False
    assert 'headers: ERROR' in out[-1] and 'Mail.ReadBasic.All' in out[-1]
