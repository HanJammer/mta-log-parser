"""/api/related/<id>: messages with the same Message-ID from other servers, proxies and tenants."""
import pytest

from mlp.core import message_key
from api.api_helpers import ts

pytestmark = pytest.mark.asyncio


def doc(id_, host, service, message_id, at):
    return {'id': id_, 'host': host, 'queue_id': id_.split(':')[-1], 'service': service, 'message_id': message_id,
            'timestamp': ts(at), 'mail_from': 'alice@example.com', 'mail_to': 'bob@example.org', 'subject': 'Hi',
            'status': {'code': 'sent', 'message': ''}, 'recipients': [], 'lines': [{'message': 'x'}]}


RELATED = [
    # Postfix logs the Message-ID without <>, the proxy and Exchange Online with them (and in other case)
    doc('mx08:AB12', 'mx08', 'submission', 'Rel-1@Example.com', '2026-12-14T10:00:01Z'),
    doc('relay:oauth-proxy-a:k1', 'relay', 'oauth-proxy-a', '<rel-1@example.com>', '2026-12-14T10:00:02Z'),
    doc('tenant-a:t-1', 'tenant-a', 'exchange-online', '<REL-1@example.com>', '2026-12-14T10:00:03Z'),
    doc('mx09:CD34', 'mx09', 'smtpd', '<other@example.com>', '2026-12-14T10:00:04Z'),
]


async def test_message_key():
    assert message_key('<Rel-1@Example.com>') == message_key('rel-1@example.com') == 'rel-1@example.com'
    assert message_key('') == message_key(None) == ''


async def test_related_across_sources(authed, db):
    d, conn = db
    await d.table('sent_mail').insert(RELATED).run(conn)
    res = await authed.get('/api/related/mx08:AB12')
    body = await res.get_json()
    assert res.status_code == 200 and body['error'] is False
    assert [r['id'] for r in body['result']] == ['relay:oauth-proxy-a:k1', 'tenant-a:t-1']
    assert 'lines' not in body['result'][0] and body['result'][1]['service'] == 'exchange-online'
    res = await authed.get('/api/related/tenant-a:t-1')
    assert [r['id'] for r in (await res.get_json())['result']] == ['mx08:AB12', 'relay:oauth-proxy-a:k1']


async def test_related_without_message_id_and_missing(authed, db):
    res = await authed.get('/api/related/mx08:CC33')     # fixture document without a Message-ID
    assert res.status_code == 200 and (await res.get_json())['result'] == []
    res = await authed.get('/api/related/nope')
    assert res.status_code == 404


async def test_related_needs_login(client, db):
    res = await client.get('/api/related/mx08:AB12')
    assert res.status_code == 401
