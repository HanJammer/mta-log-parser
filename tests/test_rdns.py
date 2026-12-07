"""Reverse DNS for "unknown" clients (mlp.rdns). Needs RethinkDB (database RETHINK_DB, default mlp_test_parser).
The real resolver was checked against a dnsmasq container; here the PTR lookup is faked."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from mlp import core, rdns, settings
from test_import import _drop_db, _reset_connection, _rethink_up

pytestmark = pytest.mark.skipif(not _rethink_up(), reason='RethinkDB is not reachable')

NAMES = {'192.0.2.50': 'ws-50.corp.example.com', '10.1.2.3': 'printer.corp.example.com'}


def _doc(ip, host='unknown'):
    return {'id': f'mx1:{ip}', 'client': {'host': host, 'ip': ip}}


@pytest.fixture
def rdb(monkeypatch):
    assert settings.rethink_db.startswith('mlp_test')
    monkeypatch.setattr(settings, 'resolve_client_names', True)
    monkeypatch.setattr(settings, 'resolve_networks', ['192.0.2.0/24', '10.0.0.0/8'])
    monkeypatch.setattr(settings, 'dns_max_lookups', 200)
    monkeypatch.setattr(settings, 'dns_lookup_budget', 30.0)
    calls = []

    async def fake_lookup(resolver, ip):
        calls.append(ip)
        if ip == '10.9.9.9':
            return None, False            # timeout / SERVFAIL
        return NAMES.get(ip), True

    monkeypatch.setattr(rdns, 'lookup_ptr', fake_lookup)
    _reset_connection()
    asyncio.run(_drop_db())
    _reset_connection()
    yield calls
    _reset_connection()
    asyncio.run(_drop_db())
    _reset_connection()


def _resolve(docs):
    async def go():
        try:
            return await rdns.resolve_client_names(docs, resolver=object())
        finally:
            await core.close_rethink(discard=True)
            core.clear_pool()
    _reset_connection()
    return asyncio.run(go())


def _cache():
    async def go():
        db, conn, r = await core.get_rethink()
        rows = {x['id']: x for x in await core.run(db.table(rdns.CACHE_TABLE), conn)}
        await core.close_rethink(discard=True)
        core.clear_pool()
        return rows
    _reset_connection()
    return asyncio.run(go())


def test_names_are_set_and_cached(rdb):
    docs = [_doc('192.0.2.50'), _doc('192.0.2.50'), _doc('10.1.2.3'), _doc('192.0.2.99'),
            _doc('198.51.100.7'),                      # outside RESOLVE_NETWORKS
            _doc('192.0.2.51', host='known.example.com')]  # Postfix already has a name
    st = _resolve(docs)
    assert st == {'addresses': 3, 'looked_up': 3, 'named': 2}
    assert sorted(rdb) == ['10.1.2.3', '192.0.2.50', '192.0.2.99']
    assert docs[0]['client'] == {'host': 'unknown', 'ip': '192.0.2.50', 'name': 'ws-50.corp.example.com'}
    assert docs[1]['client']['name'] == 'ws-50.corp.example.com'
    assert 'name' not in docs[3]['client'] and 'name' not in docs[4]['client'] and 'name' not in docs[5]['client']
    cache = _cache()
    assert cache['192.0.2.99']['name'] == '' and cache['192.0.2.99']['answered'] is True
    # the next import asks DNS nothing
    rdb.clear()
    docs = [_doc('192.0.2.50'), _doc('192.0.2.99')]
    assert _resolve(docs)['looked_up'] == 0 and rdb == []
    assert docs[0]['client']['name'] == 'ws-50.corp.example.com'


def test_expired_entries_are_refreshed_and_failures_keep_old_names(rdb):
    _resolve([_doc('192.0.2.50'), _doc('10.9.9.9')])
    old = datetime.now(timezone.utc) - timedelta(hours=settings.dns_cache_hours + 1)

    async def age():
        db, conn, r = await core.get_rethink()
        await db.table(rdns.CACHE_TABLE).update({'checked': old}).run(conn)
        await core.close_rethink(discard=True)
        core.clear_pool()
    _reset_connection()
    asyncio.run(age())
    rdb.clear()
    NAMES['192.0.2.50'] = 'renamed.corp.example.com'
    try:
        docs = [_doc('192.0.2.50'), _doc('10.9.9.9')]
        _resolve(docs)
        assert sorted(rdb) == ['10.9.9.9', '192.0.2.50']
        assert docs[0]['client']['name'] == 'renamed.corp.example.com'
    finally:
        NAMES['192.0.2.50'] = 'ws-50.corp.example.com'


def test_failed_lookup_is_retried_after_an_hour_only(rdb):
    _resolve([_doc('10.9.9.9')])
    rdb.clear()
    _resolve([_doc('10.9.9.9')])
    assert rdb == []
    assert _cache()['10.9.9.9']['answered'] is False


def test_lookups_per_run_are_capped(rdb, monkeypatch):
    monkeypatch.setattr(settings, 'dns_max_lookups', 2)
    st = _resolve([_doc(f'10.0.0.{i}') for i in range(1, 6)])
    assert st['addresses'] == 5 and st['looked_up'] == 2


def test_slow_dns_cannot_hold_the_import(rdb, monkeypatch):
    async def slow(resolver, ip):
        await asyncio.sleep(10)
        return 'never.example.com', True
    monkeypatch.setattr(rdns, 'lookup_ptr', slow)
    monkeypatch.setattr(settings, 'dns_lookup_budget', 0.5)
    t = time.monotonic()
    st = _resolve([_doc(f'10.0.1.{i}') for i in range(1, 40)])
    assert time.monotonic() - t < 5
    assert st['looked_up'] == 0 and st['named'] == 0


def test_disabled_does_nothing(rdb, monkeypatch):
    monkeypatch.setattr(settings, 'resolve_client_names', False)
    docs = [_doc('192.0.2.50')]
    assert _resolve(docs) == {'addresses': 0, 'looked_up': 0, 'named': 0}
    assert rdb == [] and 'name' not in docs[0]['client']


@pytest.mark.parametrize('name, expected', [
    ('ws-50.corp.example.com.', 'ws-50.corp.example.com'),
    ('_ldap._tcp.example.com', '_ldap._tcp.example.com'),
    ('<script>.example.com', None),
    ('a b.example.com', None),
    ('x' * 64 + '.example.com', None),
    ('', None),
])
def test_clean_name(name, expected):
    assert rdns.clean_name(name) == expected


def test_wanted_ip():
    nets = [__import__('ipaddress').ip_network(n) for n in ('10.0.0.0/8', 'fc00::/7')]
    assert rdns.wanted_ip('10.1.2.3', nets) == '10.1.2.3'
    assert rdns.wanted_ip('IPv6:fd00::1', nets) == 'fd00::1'
    assert rdns.wanted_ip('192.0.2.1', nets) is None
    assert rdns.wanted_ip('not-an-ip', nets) is None
