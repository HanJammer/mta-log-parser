"""core.distinct_values (2.11.1): the pickers' values by jumping through an index, same result as ``distinct``."""
import pytest

from mlp import core
from mlp.queries import Filters
from mlp.stats import top_recipients

pytestmark = pytest.mark.asyncio

GETTERS = {
    'host': lambda row: row['host'],
    'service': lambda row: row['service'],
    'status_code': lambda row: row['status']['code'],
    'host_service': core.host_service_index,
}


@pytest.fixture
def queries(monkeypatch):
    """ReQL of every query sent by ``core.run``."""
    seen, run = [], core.run

    async def spy(query, conn, *a, **kw):
        seen.append(str(query))
        return await run(query, conn, *a, **kw)
    monkeypatch.setattr(core, 'run', spy)
    return seen


async def both(db, conn, index):
    table = db.table('sent_mail')
    return (await core.distinct_values(table, conn, index, GETTERS[index]),
            await core.run(table.distinct(index=index), conn))


@pytest.mark.parametrize('index', list(GETTERS))
async def test_same_as_distinct_without_reading_the_index(db, queries, index):
    db, conn = db
    await db.table('sent_mail').insert([
        {'id': f'd{i}', 'host': h, 'service': s, 'status': {'code': 'sent'}}
        for i, (h, s) in enumerate([('mx08', ''), ('mx08.example.com', 'smtpd'), ('mx08', 'smtpd'), ('mx1', 'żółw'),
                                    ('MX08', 'a'), ('', 'smtpd')])]).run(conn)
    values, expected = await both(db, conn, index)
    assert values == expected and len(values) > 2
    # one step per value and the one that finds the end; the only distinct() is the one of this test
    assert len(queries) == len(values) + 2 and sum('distinct' in q for q in queries) == 1


@pytest.mark.parametrize('order', [1, -1])
async def test_long_values(db, order):
    """Cut in the index (equal keys there, then ordered by the id): none may be skipped, whichever id comes first."""
    db, conn = db
    hosts = ['x' * 400 + c for c in 'abcd'][::order] + ['mx01']
    await db.table('sent_mail').insert([{'id': f'd{i}', 'host': h} for i, h in enumerate(hosts)]).run(conn)
    values, expected = await both(db, conn, 'host')
    assert sorted(values) == sorted(expected) and set(hosts) <= set(values)


async def test_values_that_are_not_text(db, queries):
    db, conn = db
    await db.table('sent_mail').insert([{'id': f'd{i}', 'host': h} for i, h in enumerate([7, 'mx01', True])]).run(conn)
    values, expected = await both(db, conn, 'host')
    assert values == expected and 7 in values and 'mx01' in values
    assert sum('distinct' in q for q in queries) == 2


async def test_many_values_fall_back(db, monkeypatch, queries):
    db, conn = db
    monkeypatch.setattr(core, 'MAX_INDEX_STEPS', 5)
    await db.table('sent_mail').insert([{'id': f'd{i}', 'host': f'h{i:02}'} for i in range(20)]).run(conn)
    values, expected = await both(db, conn, 'host')
    assert values == expected and len(values) >= 20 and len(queries) == 5 + 2


async def test_top_recipients_hidden_flag(db):
    """``hidden`` missing, false or null = counted; true = not counted unless nothing else is left."""
    db, conn = db
    table = db.table('sent_mail')
    await table.delete().run(conn)
    await table.insert([
        {'id': 'a', 'recipients': [{'to': 'a@example.com'}, {'to': 'b@example.com', 'hidden': False},
                                   {'to': 'c@example.com', 'hidden': None}, {'to': 'arch@example.com', 'hidden': True}]},
        {'id': 'b', 'recipients': [{'to': 'arch@example.com', 'hidden': True}]},
        {'id': 'c', 'recipients': [{'to': 'a@example.com'}, {'to': 'a@example.com'}]},
        {'id': 'd', 'recipients': [], 'mail_to': 'd@example.com'},
        {'id': 'e', 'recipients': None, 'mail_to': 'd@example.com'},
        {'id': 'f', 'mail_to': '["a@example.com", "e@example.com"]'},
    ]).run(conn)
    res = {x['mail_to']: x['count'] for x in await top_recipients(table, conn, Filters(), [], {})}
    assert res == {'a@example.com': 3, 'b@example.com': 1, 'c@example.com': 1, 'arch@example.com': 1,
                   'd@example.com': 2, 'e@example.com': 1}
