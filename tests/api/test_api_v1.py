"""REST API /api/v1 and API tokens (2.10)."""
import logging
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from api.api_helpers import login, post
from mlp import access, api_v1, auth, core, settings, tokens
from mlp.queries import UNRESTRICTED

pytestmark = pytest.mark.asyncio

WINDOW = 'timestamp__gt=2026-10-01T00:00:00Z&timestamp__lt=2026-11-01T00:00:00Z'


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    monkeypatch.setattr(settings, 'api_enabled', True)
    monkeypatch.setattr(settings, 'mcp_enabled', True)
    monkeypatch.setattr(settings, 'api_rate_limit', 1000)
    tokens.rate_limiter.reset()
    tokens.clear_role_cache()
    tokens._last_used.clear()
    yield
    tokens.rate_limiter.reset()
    tokens.clear_role_cache()


async def make_token(login_='admin', scopes=('api', 'mcp'), servers=None, days=30, mode='local', scope=UNRESTRICTED):
    value, entry = await tokens.create(mode, login_, {'name': 'test', 'scopes': list(scopes), 'servers': servers,
                                                      'expires_days': days}, scope, 'test')
    return value, entry


def bearer(value):
    return {'Authorization': f'Bearer {value}'}


async def _json(res):
    return await res.get_json()


async def _operator(name='op.user', servers=access.DEFAULT):
    await auth.create_user(name, 'password123')
    await access.set_local_role(name, 'operator', None)
    if servers is not access.DEFAULT:
        await access.set_servers('local', name, servers, 'test')
    return name


async def _db():
    d, conn, _ = await core.get_rethink()
    return d, conn


# --- token lifecycle ----------------------------------------------------------------------------------------------

async def test_token_is_shown_once_and_only_its_hash_is_stored(authed, caplog):
    caplog.set_level(logging.INFO)
    res = await post(authed, '/api/tokens', {'name': 'claude', 'scopes': ['api', 'mcp'], 'expires_days': 30})
    assert res.status_code == 201, await res.get_data(as_text=True)
    body = await _json(res)
    value = body['token']
    assert tokens.TOKEN_RE.match(value) and body['entry']['prefix'] == value[:10]
    assert res.headers['Cache-Control'] == 'no-store'
    d, conn = await _db()
    rows = await d.table('api_tokens').run(conn)
    rows = [x async for x in rows] if hasattr(rows, '__aiter__') else rows
    assert len(rows) == 1 and rows[0]['hash'] == tokens.hash_token(value)
    assert value not in str(rows[0]) and value[10:] not in str(rows[0])
    listed = await (await authed.get('/api/tokens')).get_data(as_text=True)
    assert value[10:] not in listed and rows[0]['hash'] not in listed
    assert value[10:] not in caplog.text
    # the token works and is re-evaluated on use
    me = await _json(await authed.get('/api/v1/me', headers=bearer(value)))
    assert me['login'] == 'admin' and me['role'] == 'admin' and me['servers'] is None
    assert me['token']['name'] == 'claude' and 'hash' not in me['token']
    # last use recorded
    entry = (await _json(await authed.get('/api/tokens')))['tokens'][0]
    assert entry['last_used_at'] is not None and entry['expired'] is False


async def test_token_validation(authed, monkeypatch):
    cases = [({'name': '', 'scopes': ['api'], 'expires_days': 1}, 'name'),
             ({'name': 'x', 'scopes': [], 'expires_days': 1}, 'scopes'),
             ({'name': 'x', 'scopes': ['admin'], 'expires_days': 1}, 'scopes'),
             ({'name': 'x', 'scopes': ['api'], 'expires_days': 9999}, 'expires_days'),
             ({'name': 'x', 'scopes': ['api'], 'expires_days': None}, 'expires_days'),
             ({'name': 'x', 'scopes': ['api'], 'expires_days': 5, 'servers': ['bad host']}, 'servers')]
    for body, field in cases:
        res = await post(authed, '/api/tokens', body)
        assert res.status_code == 400, body
        assert field in (await _json(res))['errors'], body
    monkeypatch.setattr(settings, 'api_token_max_days', 0)
    res = await post(authed, '/api/tokens', {'name': 'forever', 'scopes': ['api'], 'expires_days': None})
    assert res.status_code == 201 and (await _json(res))['entry']['expires_at'] is None


async def test_token_management_needs_csrf_and_a_session(authed):
    res = await authed.open('/api/tokens', method='POST', json={'name': 'x', 'scopes': ['api'], 'expires_days': 1})
    assert res.status_code == 403 and (await _json(res))['error_code'] == 'CSRF_FAILED'
    value, entry = await make_token()
    res = await authed.open(f'/api/tokens/{entry["id"]}', method='DELETE')
    assert res.status_code == 403 and (await _json(res))['error_code'] == 'CSRF_FAILED'
    # a bearer token never authenticates the session API (token management, administration)
    client = authed.app.test_client()       # no session cookie
    for path in ('/api/tokens', '/api/admin/tokens', '/api/admin/settings', '/api/emails'):
        assert (await client.get(path, headers=bearer(value))).status_code == 401, path
    res = await post(client, '/api/tokens', {'name': 'y', 'scopes': ['api'], 'expires_days': 1}, headers=bearer(value))
    assert res.status_code == 401


async def test_session_cookie_is_not_accepted(authed):
    for path in ('/api/v1/me', f'/api/v1/messages?{WINDOW}'):
        res = await authed.get(path)
        assert res.status_code == 401, path
        assert res.headers['WWW-Authenticate'].startswith('Bearer')
    res = await post(authed, '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
    assert res.status_code == 401


async def test_switches_off_answer_404(authed, monkeypatch):
    value, _ = await make_token()
    monkeypatch.setattr(settings, 'api_enabled', False)
    monkeypatch.setattr(settings, 'mcp_enabled', False)
    for path in ('/api/v1/me', '/api/v1/openapi.json', '/api/v1/messages', '/api/v1/nope'):
        res = await authed.get(path, headers=bearer(value))
        assert res.status_code == 404 and (await _json(res))['error_code'] == 'NOT_FOUND', path
    assert (await authed.post('/api/v1/me', headers=bearer(value))).status_code == 404
    for method in ('GET', 'POST', 'DELETE'):
        res = await authed.open('/mcp', method=method, headers=bearer(value), json={})
        assert res.status_code == 404, method
    assert (await post(authed, '/api/tokens', {'name': 'x', 'scopes': ['api'], 'expires_days': 1})).status_code == 404
    session = await _json(await authed.get('/api/session'))
    assert session['config']['api'] == {'api': False, 'mcp': False, 'tokens': False}
    # admins still see and revoke tokens
    assert len((await _json(await authed.get('/api/admin/tokens')))['tokens']) == 1
    # one switch on: only its part answers
    monkeypatch.setattr(settings, 'mcp_enabled', True)
    assert (await authed.get('/api/v1/me', headers=bearer(value))).status_code == 404
    res = await post(authed, '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, headers=bearer(value))
    assert res.status_code == 200


async def test_expired_revoked_and_deleted(app, authed, db):
    value, entry = await make_token()
    c = app.test_client()
    assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 200
    d, conn = await _db()
    await d.table('api_tokens').get(entry['id']).update(
        {'expires_at': datetime.now(timezone.utc) - timedelta(seconds=1)}).run(conn)
    res = await c.get('/api/v1/me', headers=bearer(value))
    assert res.status_code == 401 and (await _json(res))['error_code'] == 'INVALID_TOKEN'
    assert 'invalid_token' in res.headers['WWW-Authenticate']
    listed = (await _json(await authed.get('/api/tokens')))['tokens']
    assert listed[0]['expired'] is True

    value, entry = await make_token()
    assert (await post(authed, f'/api/tokens/{entry["id"]}', method='DELETE')).status_code == 204
    assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 401
    assert (await post(authed, f'/api/tokens/{entry["id"]}', method='DELETE')).status_code == 404

    # a deleted account: its tokens go with it; a token whose owner vanished otherwise is refused too
    await _operator('gone.user')
    value, _ = await make_token('gone.user')
    value2, _ = await make_token('gone.user')
    assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 200
    await auth.delete_user('gone.user')            # without the API: rows stay, the check still refuses
    assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 401
    await auth.create_user('gone.user', 'password123')
    assert (await post(authed, '/api/users/gone.user', method='DELETE')).status_code == 204
    d, conn = await _db()
    assert await d.table('api_tokens').filter({'login': 'gone.user'}).count().run(conn) == 0
    assert (await c.get('/api/v1/me', headers=bearer(value2))).status_code == 401

    for bad in ('mlp_short', 'Bearer', tokens.new_token()):
        assert (await c.get('/api/v1/me', headers=bearer(bad))).status_code == 401
    res = await c.get('/api/v1/me', headers={'Authorization': 'Basic abc'})
    assert res.status_code == 401 and (await _json(res))['error_code'] == 'UNAUTHORIZED'


async def test_role_is_evaluated_on_every_request(app, authed, db, monkeypatch):
    await _operator('op.user', servers=['mx08'])
    value, _ = await make_token('op.user')
    c = app.test_client()
    me = await _json(await c.get('/api/v1/me', headers=bearer(value)))
    assert me['role'] == 'operator' and me['servers'] == ['mx08']
    await access.set_local_role('op.user', 'admin', 'test')
    me = await _json(await c.get('/api/v1/me', headers=bearer(value)))
    assert me['role'] == 'admin' and me['servers'] is None
    # the auth mode changed (LDAP now): local tokens stop working
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://dc1.example.com')
    assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 401


async def test_ldap_owner_role_cache(app, db, monkeypatch):
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://dc1.example.com')
    monkeypatch.setattr(settings, 'ldap_admin_group', 'mlp_admins')
    state = {'role': 'operator', 'calls': 0, 'fail': False}

    async def lookup(login):
        state['calls'] += 1
        if state['fail']:
            raise auth.AuthError('LDAP_UNREACHABLE', 'down', 503)
        return state['role'] is not None, state['role']
    monkeypatch.setattr(auth, 'ldap_lookup_role', lookup)
    value, _ = await make_token('jdoe', mode='ldap')
    c = app.test_client()
    assert (await _json(await c.get('/api/v1/me', headers=bearer(value))))['role'] == 'operator'
    assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 200
    assert state['calls'] == 1                          # cached for ROLE_RECHECK_MINUTES
    # LDAP down: the known role stays
    state['fail'] = True
    tokens._ldap_roles['ldap:jdoe'] = (tokens._ldap_roles['ldap:jdoe'][0], -10 ** 9, tokens._ldap_roles['ldap:jdoe'][2])
    assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 200
    # no role any more
    state.update(fail=False, role=None)
    tokens.clear_role_cache()
    assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 401
    # LDAP down and no known role: 503
    state['fail'] = True
    tokens.clear_role_cache()
    res = await c.get('/api/v1/me', headers=bearer(value))
    assert res.status_code == 503 and (await _json(res))['error_code'] == 'LDAP_UNREACHABLE'


async def test_server_subset_only_narrows(app, authed, db):
    await _operator('op.user', servers=['mx08'])
    op = app.test_client()
    assert (await login(op, 'op.user', 'password123')).status_code == 200
    res = await post(op, '/api/tokens', {'name': 'x', 'scopes': ['api'], 'expires_days': 1, 'servers': ['mx08', 'mx09']})
    assert res.status_code == 400 and 'mx09' in (await _json(res))['errors']['servers']
    res = await post(op, '/api/tokens', {'name': 'x', 'scopes': ['api'], 'expires_days': 1, 'servers': ['mx08']})
    assert res.status_code == 201
    op_value = (await _json(res))['token']
    # the admin's token limited to mx09
    value, _ = await make_token(servers=['mx09'])
    c = app.test_client()
    body = await _json(await c.get(f'/api/v1/messages?{WINDOW}', headers=bearer(value)))
    assert {m['host'] for m in body['items']} == {'mx09'}
    assert (await _json(await c.get('/api/v1/me', headers=bearer(value))))['servers'] == ['mx09']
    # the operator loses mx08: the token (listing mx08) sees nothing, it cannot widen the owner's access
    await access.set_servers('local', 'op.user', ['mx09'], 'test')
    body = await _json(await c.get(f'/api/v1/messages?{WINDOW}', headers=bearer(op_value)))
    assert body['total'] == 0
    assert (await _json(await c.get('/api/v1/me', headers=bearer(op_value))))['servers'] == []


async def test_scope_and_rate_limit(app, db, user, monkeypatch):
    value, _ = await make_token(scopes=['mcp'])
    c = app.test_client()
    res = await c.get('/api/v1/me', headers=bearer(value))
    assert res.status_code == 403 and (await _json(res))['error_code'] == 'INSUFFICIENT_SCOPE'
    assert 'insufficient_scope' in res.headers['WWW-Authenticate']
    monkeypatch.setattr(settings, 'api_rate_limit', 3)
    value, _ = await make_token()
    for _ in range(3):
        assert (await c.get('/api/v1/me', headers=bearer(value))).status_code == 200
    res = await c.get('/api/v1/me', headers=bearer(value))
    assert res.status_code == 429 and (await _json(res))['error_code'] == 'RATE_LIMITED'
    assert int(res.headers['Retry-After']) >= 1
    other, _ = await make_token()             # per token
    assert (await c.get('/api/v1/me', headers=bearer(other))).status_code == 200


async def test_operators_and_token_management_of_others(app, authed, db, monkeypatch):
    await _operator()
    op = app.test_client()
    assert (await login(op, 'op.user', 'password123')).status_code == 200
    assert (await _json(await op.get('/api/session')))['config']['api']['tokens'] is True
    res = await post(op, '/api/tokens', {'name': 'mine', 'scopes': ['mcp'], 'expires_days': 7})
    assert res.status_code == 201
    op_id = (await _json(res))['entry']['id']
    _, admin_entry = await make_token()
    assert (await op.get('/api/admin/tokens')).status_code == 403
    assert [t['id'] for t in (await _json(await op.get('/api/tokens')))['tokens']] == [op_id]
    assert (await post(op, f'/api/tokens/{admin_entry["id"]}', method='DELETE')).status_code == 404
    everyone = (await _json(await authed.get('/api/admin/tokens')))['tokens']
    assert {t['login'] for t in everyone} == {'admin', 'op.user'}
    assert (await post(authed, f'/api/tokens/{op_id}', method='DELETE')).status_code == 204
    monkeypatch.setattr(settings, 'api_operators_may_create_tokens', False)
    res = await post(op, '/api/tokens', {'name': 'mine', 'scopes': ['mcp'], 'expires_days': 7})
    assert res.status_code == 403 and (await _json(res))['error_code'] == 'TOKENS_NOT_ALLOWED'
    assert (await _json(await op.get('/api/session')))['config']['api']['tokens'] is False
    assert (await post(authed, '/api/tokens', {'name': 'a', 'scopes': ['api'], 'expires_days': 1})).status_code == 201


# --- endpoints ------------------------------------------------------------------------------------------------------

async def test_openapi_matches_the_routes(client, db):
    res = await client.get('/api/v1/openapi.json')          # no token needed
    assert res.status_code == 200
    spec = await _json(res)
    assert spec['openapi'].startswith('3.1')
    assert sorted(spec['paths']) == api_v1.routes(client.app)
    assert sorted(spec['paths']) == sorted(api_v1.BASE + ep.path for ep in api_v1.ENDPOINTS)
    for path, item in spec['paths'].items():
        assert list(item) == ['get'], path
        op = item['get']
        assert op['operationId'] and op['summary'] and '200' in op['responses']
        for p in op['parameters']:
            assert p['description'] and p['schema'], (path, p['name'])
    names = {p['name'] for p in spec['paths']['/api/v1/messages']['get']['parameters']}
    assert {'mail_from', 'mail_from__not', 'mail_from__eq', 'status.code__eq', 'timestamp__gt', 'unique'} <= names


async def test_openapi_with_prefix(make_app, db):
    c = make_app('/logs').test_client()
    spec = await _json(await c.get('/logs/api/v1/openapi.json'))
    assert spec['servers'] == [{'url': '/logs'}]
    assert sorted(spec['paths']) == api_v1.routes(c.app)


ENDPOINT_CALLS = [
    '/api/v1/me', '/api/v1/servers', '/api/v1/facets', f'/api/v1/messages?{WINDOW}&limit=2&page=2',
    '/api/v1/messages/mx08:25CF61E7BCF', '/api/v1/messages/mx08:25CF61E7BCF/thread',
    f'/api/v1/stats/summary?{WINDOW}', f'/api/v1/stats/timeline?{WINDOW}&bucket=day',
    f'/api/v1/stats/top-senders?{WINDOW}', f'/api/v1/stats/top-recipients?{WINDOW}',
    f'/api/v1/stats/top-relays?{WINDOW}', f'/api/v1/stats/by-host?{WINDOW}',
    f'/api/v1/stats/delivery-problems?{WINDOW}', f'/api/v1/stats/campaigns?{WINDOW}&min_count=1', f'/api/v1/flows?{WINDOW}',
]


@pytest.mark.parametrize('path', ENDPOINT_CALLS)
async def test_every_endpoint_answers(client, user, path):
    value, _ = await make_token()
    res = await client.get(path, headers=bearer(value))
    assert res.status_code == 200, await res.get_data(as_text=True)
    assert res.headers['Cache-Control'] == 'no-store'


async def test_endpoint_results(client, user):
    value, _ = await make_token()
    h = bearer(value)
    page = await _json(await client.get(f'/api/v1/messages?{WINDOW}&limit=2', headers=h))
    assert page['total'] == 5 and page['total_pages'] == 3 and len(page['items']) == 2
    assert 'lines' not in page['items'][0] and page['window']['defaulted'] is False
    # no date filter: the last GUI_MAX_LOG_PERIOD minutes (the fixtures are older)
    page = await _json(await client.get('/api/v1/messages', headers=h))
    assert page['total'] == 0 and page['window']['defaulted'] is True and page['window']['from']
    doc = await _json(await client.get('/api/v1/messages/mx08:25CF61E7BCF', headers=h))
    assert doc['lines'] and doc['host'] == 'mx08'
    res = await client.get('/api/v1/messages/nope', headers=h)
    assert res.status_code == 404 and (await _json(res))['error_code'] == 'NOT_FOUND'
    thread = await _json(await client.get('/api/v1/messages/mx08:25CF61E7BCF/thread', headers=h))
    assert [x['id'] for x in thread['items']] == ['mx08:25CF61E7BCF'] and thread['total'] == 1
    summary = await _json(await client.get(f'/api/v1/stats/summary?{WINDOW}', headers=h))
    assert summary['total'] == 5 and summary['by_status']['bounced'] == 1
    problems = await _json(await client.get(f'/api/v1/stats/delivery-problems?{WINDOW}&group_by=dsn', headers=h))
    assert {x['key']: x['count'] for x in problems['items']} == {'4.4.1': 1, '5.1.1': 1}
    by_domain = await _json(await client.get(
        f'/api/v1/stats/delivery-problems?{WINDOW}&group_by=recipient_domain&statuses=deferred,bounced,reject', headers=h))
    assert {x['key']: x['count'] for x in by_domain['items']} == {'example.com': 1, 'example.org': 2}
    camp = await _json(await client.get(f'/api/v1/stats/campaigns?{WINDOW}&group_by=sender&min_count=2', headers=h))
    assert camp['items'][0]['sender'] == 'alice@example.com' and camp['items'][0]['count'] == 2
    top = await _json(await client.get(f'/api/v1/stats/top-senders?{WINDOW}&limit=1', headers=h))
    assert top['items'] == [{'value': 'alice@example.com', 'count': 2}]
    servers = await _json(await client.get('/api/v1/servers', headers=h))
    assert [s['host'] for s in servers['items']] == ['', 'mx08', 'mx09']
    for bad in (f'/api/v1/messages?{WINDOW}&nope=1', f'/api/v1/messages?{WINDOW}&order=evil',
                f'/api/v1/stats/delivery-problems?{WINDOW}&group_by=evil', '/api/v1/messages?timestamp__gt=yesterday'):
        res = await client.get(bad, headers=h)
        assert res.status_code == 400, bad
        assert set(await _json(res)) >= {'error_code', 'message'}
    res = await client.post('/api/v1/messages', headers=h)
    assert res.status_code == 405
