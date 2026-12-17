"""/api/flows: log sources as nodes, the mail between them (threads by Message-ID) as edges."""
import pytest
from werkzeug.datastructures import MultiDict

from mlp import core, flows, settings
from api.api_helpers import ts

pytestmark = pytest.mark.asyncio

WINDOW = 'timestamp__gt=2026-12-14T00:00:00Z&timestamp__lt=2026-12-15T00:00:00Z'


@pytest.fixture(autouse=True)
def _no_cache():
    flows.clear_cache()
    yield
    flows.clear_cache()


def doc(id_, host, service, at, code='sent', message_id='', first_line='x', sasl='', relay=None):
    return {'id': id_, 'host': host, 'queue_id': id_.split(':')[-1], 'service': service, 'message_id': message_id,
            'timestamp': ts(at), 'mail_from': 'alice@example.com', 'mail_to': 'bob@example.org',
            'status': {'code': code, 'message': ''}, 'sasl_username': sasl, 'recipients': [],
            'relay': relay if relay is not None else {'host': 'mx.example.org', 'ip': '192.0.2.10', 'port': '25'},
            'lines': [{'timestamp': ts(at), 'message': first_line}]}


PROXY_LINE = 'Accepting new connection from [::ffff:192.0.2.30]:55124 to SMTP server at [::]:587'
PROXY_RELAY = {'host': 'smtp.example.net', 'ip': '', 'port': '587'}
DOCS = [
    # t1: submission on mx08 (a content filter injects it again: two documents) -> proxy-a on mx09 -> tenant-a
    doc('mx08:A1', 'mx08', 'submission', '2026-12-14T10:00:01Z', message_id='T1@example.com', sasl='alice'),
    doc('mx08:A2', 'mx08', 'smtpd', '2026-12-14T10:00:01.500Z', message_id='t1@example.com'),
    doc('mx09:P1', 'mx09', 'proxy-a', '2026-12-14T10:00:02Z', message_id='<t1@example.com>', first_line=PROXY_LINE,
        relay=PROXY_RELAY),
    doc('tenant-a:E1', 'tenant-a', 'exchange-online', '2026-12-14T10:00:03Z', message_id='<T1@EXAMPLE.COM>',
        relay={'ip': '203.0.113.5'}),
    # t2: mx08 -> proxy-a, refused by the cloud (bounced) -> no tenant document
    doc('mx08:B1', 'mx08', 'smtpd', '2026-12-14T11:00:00Z', message_id='t2@example.com'),
    doc('mx09:P2', 'mx09', 'proxy-a', '2026-12-14T11:00:01Z', 'bounced', '<t2@example.com>', "--> b'MAIL FROM:<a>'",
        relay=PROXY_RELAY),
    # t3: mx08 -> tenant-a, quarantined there (the same instant: the tenant comes after the server)
    doc('tenant-a:E3', 'tenant-a', 'exchange-online', '2026-12-14T12:00:00Z', 'quarantined', '<t3@example.com>'),
    doc('mx08:C1', 'mx08', 'smtpd', '2026-12-14T12:00:00Z', message_id='t3@example.com'),
    # a NOQUEUE reject (no Message-ID) and a local delivery
    doc('mx08:R1', 'mx08', 'smtpd', '2026-12-14T13:00:00Z', 'reject'),
    doc('mx08:L1', 'mx08', 'smtpd', '2026-12-14T14:00:00Z', message_id='l1@example.com',
        relay={'host': 'mx08.example.com', 'ip': 'private/dovecot-lmtp', 'port': ''}),
]


async def _get(client, qs):
    res = await client.get('/api/flows?' + qs)
    body = await res.get_json()
    assert res.status_code == 200, body
    return body


def _edges(body):
    return {(e['source'], e['target']): (e['count'], e['statuses']) for e in body['edges']}


async def test_flows_graph(authed, db):
    d, conn = db
    await d.table('sent_mail').insert(DOCS).run(conn)
    body = await _get(authed, WINDOW)
    assert body['error'] is False and body['capped'] is False and body['docs'] == len(DOCS)
    assert body['threads'] == 3
    nodes = {n['id']: n for n in body['nodes']}
    assert set(nodes) == {'server:mx08', 'proxy:mx09/proxy-a', 'tenant:tenant-a', 'in:clients', 'in:other',
                          'out:local', 'out:remote'}
    assert nodes['server:mx08']['kind'] == 'server' and nodes['server:mx08']['count'] == 6
    assert nodes['server:mx08']['statuses'] == {'sent': 5, 'reject': 1}
    assert nodes['server:mx08']['services'] == {'submission': 1, 'smtpd': 5}
    assert nodes['proxy:mx09/proxy-a']['kind'] == 'proxy' and nodes['proxy:mx09/proxy-a']['service'] == 'proxy-a'
    assert nodes['tenant:tenant-a']['statuses'] == {'sent': 1, 'quarantined': 1}
    assert nodes['in:other']['kind'] == 'origin' and nodes['out:local']['kind'] == 'destination'
    assert _edges(body) == {
        ('in:clients', 'server:mx08'): (1, {'sent': 1}),
        ('in:other', 'server:mx08'): (4, {'sent': 3, 'reject': 1}),
        ('server:mx08', 'proxy:mx09/proxy-a'): (2, {'sent': 2}),
        ('proxy:mx09/proxy-a', 'tenant:tenant-a'): (1, {'sent': 1}),
        ('proxy:mx09/proxy-a', 'out:remote'): (1, {'bounced': 1}),
        ('server:mx08', 'tenant:tenant-a'): (1, {'quarantined': 1}),
        ('tenant:tenant-a', 'out:remote'): (1, {'sent': 1}),
        ('server:mx08', 'out:local'): (1, {'sent': 1}),
    }
    assert nodes['out:remote']['count'] == 2 and nodes['out:remote']['statuses'] == {'sent': 1, 'bounced': 1}


async def test_flows_filters_select_documents(authed, db):
    d, conn = db
    await d.table('sent_mail').insert(DOCS).run(conn)
    body = await _get(authed, WINDOW + '&host__eq=mx08')
    assert {n['id'] for n in body['nodes']} == {'server:mx08', 'in:clients', 'in:other', 'out:local', 'out:remote'}
    assert body['threads'] == 0
    body = await _get(authed, WINDOW + '&status.code__eq=quarantined')
    assert _edges(body) == {('in:other', 'tenant:tenant-a'): (1, {'quarantined': 1})}
    res = await authed.get('/api/flows?nope=1')
    assert res.status_code == 400


async def test_flows_caps(authed, db, monkeypatch):
    d, conn = db
    await d.table('sent_mail').insert(DOCS).run(conn)
    monkeypatch.setattr(settings, 'flows_max_docs', 3)
    body = await _get(authed, WINDOW)
    # the newest documents are kept: the local delivery (14:00) and the reject (13:00); the two of 12:00 would be too many
    assert body['capped'] is True and body['docs'] == 2
    assert '2026-12-14T12:00:00' < body['range']['from'] < '2026-12-14T13:00:00'
    edges = _edges(body)
    assert edges[('server:mx08', 'out:local')] == (1, {'sent': 1})
    assert edges[('in:other', 'server:mx08')][1]['reject'] == 1
    flows.clear_cache()
    monkeypatch.setattr(settings, 'flows_max_docs', 1000)
    body = await _get(authed, 'timestamp__gt=2026-01-01T00:00:00Z&timestamp__lt=2026-12-15T00:00:00Z')
    assert body['capped'] is True and body['docs'] == len(DOCS)       # the fixture documents are older
    assert body['range'] == {'from': '2026-11-14T00:00:00+00:00', 'to': '2026-12-15T00:00:00+00:00'}


async def test_flows_cache(authed, db):
    d, conn = db
    await d.table('sent_mail').insert(DOCS).run(conn)
    first = await _get(authed, WINDOW)
    d, conn, _ = await core.get_rethink()       # the request has closed the fixture's connection
    await d.table('sent_mail').get('mx08:L1').delete().run(conn)
    assert await _get(authed, WINDOW) == first
    flows.clear_cache()
    assert (await _get(authed, WINDOW))['docs'] == len(DOCS) - 1


async def test_cache_key_rounds_time_bounds():
    a = flows.cache_key('admin', MultiDict([('timestamp__gt', '2026-12-14T10:00:01Z'), ('host__eq', 'mx08')]))
    b = flows.cache_key('admin', MultiDict([('host__eq', 'mx08'), ('timestamp__gt', '2026-12-14T10:00:03Z')]))
    c = flows.cache_key('other', MultiDict([('host__eq', 'mx08'), ('timestamp__gt', '2026-12-14T10:00:03Z')]))
    assert a == b != c


async def test_flows_empty_and_login(client, authed, db):
    d, conn = db
    await d.table('sent_mail').delete().run(conn)
    body = await _get(authed, '')
    assert body['nodes'] == [] and body['edges'] == [] and body['capped'] is False and body['docs'] == 0
    await authed.post('/api/logout', headers={'X-Requested-With': 'mlp', 'Content-Type': 'application/json'})
    res = await client.get('/api/flows')
    assert res.status_code == 401
