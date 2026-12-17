"""/api/emails?unique=1 (2.8): one entry per mail; /api/related returns whole documents for the message flow."""
import pytest
import pytest_asyncio

from mlp import threads
from api.api_helpers import ts

pytestmark = pytest.mark.asyncio


def doc(id_, message_id, at, **kw):
    d = {'id': id_, 'host': id_.split(':')[0], 'queue_id': id_.split(':')[-1], 'service': 'smtpd',
         'message_id': message_id, 'timestamp': ts(at), 'first_attempt': ts(at), 'last_attempt': ts(at),
         'mail_from': 'alice@example.com', 'mail_to': 'bob@example.org', 'subject': 'Hi',
         'client': {'host': 'unknown', 'ip': '192.0.2.150'}, 'relay': {'host': 'mx.example.org', 'port': 25},
         'recipients': [{'to': 'bob@example.org', 'status': {'code': 'sent', 'message': '250 ok'}}],
         'status': {'code': 'sent', 'message': ''}, 'lines': [{'message': 'x'}]}
    d.update(kw)
    return d


THREAD = [
    doc('mx08:AB12', 'Flow-1@Example.com', '2026-12-14T10:00:01+00:00', service='submission'),
    doc('relay:k1', '<flow-1@example.com>', '2026-12-14T10:00:02+00:00', service='proxy-a'),
    doc('tenant-a:t1', '<FLOW-1@example.com>', '2026-12-14T10:00:04+00:00', service='exchange-online',
        status={'code': 'deferred', 'message': 'Pending'}),
    doc('mx09:CD34', '<solo@example.com>', '2026-12-14T10:00:03+00:00'),
    doc('mx09:NOID', None, '2026-12-14T10:00:05+00:00'),
]
WINDOW = 'timestamp__gt=2026-12-14T09:00:00Z&timestamp__lt=2026-12-14T11:00:00Z'


@pytest_asyncio.fixture
async def threaded(db):
    d, conn = db
    await d.table('sent_mail').insert(THREAD).run(conn)
    await d.table('sent_mail').index_wait().run(conn)
    await threads.backfill()          # every document of the fixture, too
    return d, conn


async def test_unique_list_and_count(authed, threaded):
    res = await authed.get(f'/api/emails?{WINDOW}&order=timestamp&order_dir=asc')
    body = await res.get_json()
    assert body['count'] == 5
    res = await authed.get(f'/api/emails?{WINDOW}&unique=1&order=timestamp&order_dir=asc')
    body = await res.get_json()
    assert res.status_code == 200 and body['count'] == 3 and body['total_pages'] == 1
    assert [e['id'] for e in body['result']] == ['mx08:AB12', 'mx09:CD34', 'mx09:NOID']
    assert [e['thread_size'] for e in body['result']] == [3, 1, 1]
    assert all(e['thread_first'] is True and 'lines' not in e for e in body['result'])


async def test_unique_paging_orders_and_filters(authed, threaded):
    # newest first through the sparse index, one per page
    seen = []
    for page in (1, 2, 3):
        body = await (await authed.get(f'/api/emails?{WINDOW}&unique=true&order=timestamp&limit=1&page={page}')).get_json()
        assert body['count'] == 3 and body['total_pages'] == 3
        seen += [e['id'] for e in body['result']]
    assert seen == ['mx09:NOID', 'mx09:CD34', 'mx08:AB12']
    # another order and no time range: the index serves the filter and the count
    body = await (await authed.get('/api/emails?unique=1&order=last_attempt&order_dir=desc&limit=50')).get_json()
    ids = [e['id'] for e in body['result']]
    assert 'relay:k1' not in ids and 'tenant-a:t1' not in ids and body['count'] == len(ids)
    # a filter applies to the first entry of each mail
    body = await (await authed.get(f'/api/emails?{WINDOW}&unique=1&host__eq=tenant-a')).get_json()
    assert body['count'] == 0
    body = await (await authed.get(f'/api/emails?{WINDOW}&unique=1&service=submission')).get_json()
    assert [e['id'] for e in body['result']] == ['mx08:AB12']
    # a range on another date field takes the index; the thread filter still applies
    body = await (await authed.get('/api/emails?unique=1&last_attempt__gt=2026-12-14T09:00:00Z'
                                   '&last_attempt__lt=2026-12-14T11:00:00Z')).get_json()
    assert sorted(e['id'] for e in body['result']) == ['mx08:AB12', 'mx09:CD34', 'mx09:NOID']
    body = await (await authed.get(f'/api/emails?{WINDOW}&unique=0')).get_json()
    assert body['count'] == 5


async def test_unique_invalid_and_stats(authed, threaded):
    res = await authed.get('/api/emails?unique=maybe')
    assert res.status_code == 400 and (await res.get_json())['error_code'] == 'INVALID_FILTER'
    body = await (await authed.get(f'/api/stats?by_host=1&{WINDOW}&unique=1')).get_json()
    assert {h['host']: h['count'] for h in body} == {'mx08': 1, 'mx09': 2}
    body = await (await authed.get('/api/stats?statuses=deferred&unique=1')).get_json()
    assert body['deferred'] == 1      # the fixture's deferred message; the tenant's entry is not the first


async def test_unique_before_backfill(authed, db):
    """Documents without thread fields (imported before 2.8, not computed yet) count as the first of their thread."""
    d, conn = db
    await d.table('sent_mail').insert(THREAD).run(conn)
    body = await (await authed.get(f'/api/emails?{WINDOW}&unique=1')).get_json()
    assert body['count'] == 5


async def test_related_whole_documents(authed, threaded):
    body = await (await authed.get('/api/related/relay:k1')).get_json()
    assert body['total'] == 2
    rows = body['result']
    assert [r['id'] for r in rows] == ['mx08:AB12', 'tenant-a:t1']
    assert all('lines' not in r for r in rows)
    first = rows[0]
    assert first['client'] == {'host': 'unknown', 'ip': '192.0.2.150'}
    assert first['recipients'][0]['status']['code'] == 'sent' and first['last_attempt']
    assert first['thread_size'] == 3 and first['thread_first'] is True
    body = await (await authed.get('/api/related/mx09:NOID')).get_json()
    assert body == {'error': False, 'result': [], 'total': 0}
