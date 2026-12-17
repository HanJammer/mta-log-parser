"""Exchange Online headers through the real save path (RethinkDB) and the web API: a rebuild without the header lines
keeps auth and hops (the save merges top-level fields) and replaces lines; the list has auth but not hops."""
import pytest

from mlp.main import save_documents
from api.api_helpers import ts

pytestmark = pytest.mark.asyncio

DOC = {
    'id': 'tenant-a:0123456789ABCDEF0123', 'host': 'tenant-a', 'queue_id': '0123456789ABCDEF0123',
    'service': 'exchange-online', 'message_id': '<h-1@example.com>', 'timestamp': ts('2026-12-14T11:30:00Z'),
    'first_attempt': ts('2026-12-14T11:30:00Z'), 'last_attempt': ts('2026-12-14T11:30:00Z'),
    'mail_from': 'alice@example.com', 'mail_to': 'bob@example.net', 'subject': 'Quarterly report',
    'status': {'code': 'sent', 'message': 'Delivered (Exchange Online message trace)'}, 'recipients': [],
}


async def test_rebuild_keeps_auth_and_hops_and_the_list_leaves_hops_out(authed, db):
    first = dict(DOC, auth={'spf': 'pass', 'dkim': 'pass', 'dmarc': 'pass', 'scl': 1},
                 hops=[{'hop': 1, 'from': 'mail.example.com', 'by': 'mx.example.net', 'with': 'ESMTPS',
                        'time': '2026-12-14T11:29:58+00:00', 'delay': None}],
                 lines=[{'timestamp': ts('2026-12-14T11:30:00Z'),
    'first_attempt': ts('2026-12-14T11:30:00Z'), 'last_attempt': ts('2026-12-14T11:30:00Z'), 'queue_id': DOC['queue_id'], 'message': 'Delivered'},
                        {'timestamp': ts('2026-12-14T11:30:00Z'),
    'first_attempt': ts('2026-12-14T11:30:00Z'), 'last_attempt': ts('2026-12-14T11:30:00Z'), 'queue_id': DOC['queue_id'],
                         'message': 'Header Authentication-Results: spf=pass'}])
    assert (await save_documents([first]))['errors'] == 0
    rebuilt = dict(DOC, lines=[{'timestamp': ts('2026-12-14T11:30:00Z'),
    'first_attempt': ts('2026-12-14T11:30:00Z'), 'last_attempt': ts('2026-12-14T11:30:00Z'), 'queue_id': DOC['queue_id'],
                                'message': 'Delivered again'}])
    assert (await save_documents([rebuilt]))['errors'] == 0

    doc = await (await authed.get(f'/api/emails/{DOC["id"]}')).get_json()
    assert doc['auth']['spf'] == 'pass' and doc['hops'][0]['by'] == 'mx.example.net'
    assert [ln['message'] for ln in doc['lines']] == ['Delivered again']

    listed = await (await authed.get('/api/emails?host__eq=tenant-a')).get_json()
    (row,) = listed['result']
    assert row['auth']['dmarc'] == 'pass' and 'hops' not in row and 'lines' not in row
