"""Administration (2.8): settings store and panel API, roles, per-server access on every data endpoint."""
import logging
from datetime import datetime, timezone

import pytest
import pytest_asyncio

from api.api_helpers import login, post
from mlp import settings_registry as reg
from mlp import access, auth, config_store, core, settings, threads

pytestmark = pytest.mark.asyncio


async def _json(res):
    return await res.get_json()


async def _operator(name='op.user', servers=access.DEFAULT):
    await auth.create_user(name, 'password123')
    await access.set_local_role(name, 'operator', None)
    if servers is not access.DEFAULT:
        await access.set_servers('local', name, servers, 'test')
    return name


async def _client_for(app, name):
    c = app.test_client()
    res = await login(c, name, 'password123')
    assert res.status_code == 200, await res.get_data(as_text=True)
    return c


async def _db():
    """A connection of the test's own context (requests release theirs when they end)."""
    d, conn, _ = await core.get_rethink()
    return d, conn


def _by_key(data):
    return {d['key']: d for d in data['settings']}


# --- settings API -----------------------------------------------------------------------------------

async def test_settings_list_sources_and_bootstrap(authed):
    data = await _json(await authed.get('/api/admin/settings'))
    items = _by_key(data)
    assert data['groups'][-1] == 'bootstrap'
    assert items['MAIL_DOMAIN']['source'] in ('default', 'env') and items['MAIL_DOMAIN']['bootstrap'] is False
    for key in ('RETHINK_HOST', 'RETHINK_DB', 'SECRET_KEY', 'PATH_PREFIX', 'MAIL_LOG_PATH', 'LOCK_FILE', 'HOST',
                'PARSE_INTERVAL'):
        assert items[key]['bootstrap'] is True, key
    assert items['HOST']['shell'] is True
    assert items['SECRET_KEY']['value'] is None and items['LDAP_BIND_DN_PWD']['value'] is None
    assert items['MAIL_LOG_FILENAME']['type'] == 'list' and isinstance(items['MAIL_LOG_FILENAME']['value'], list)


async def test_settings_change_applies_and_resets(authed, monkeypatch, caplog):
    monkeypatch.setenv('MAIL_DOMAIN', 'env.example.com')
    caplog.set_level(logging.INFO, logger='mlp.config_store')
    res = await post(authed, '/api/admin/settings', {'values': {'MAIL_DOMAIN': 'panel.example.com', 'MAX_LIMIT': 300}},
                     method='PUT')
    assert res.status_code == 200, await res.get_data(as_text=True)
    items = _by_key(await _json(res))
    assert items['MAIL_DOMAIN']['source'] == 'panel' and items['MAIL_DOMAIN']['value'] == 'panel.example.com'
    assert items['MAIL_DOMAIN']['env'] == 'env.example.com' and items['MAIL_DOMAIN']['updated_by'] == 'admin'
    assert settings.mail_domain == 'panel.example.com' and settings.max_limit == 300
    session = await _json(await authed.get('/api/session'))
    assert session['config']['mail_domain'] == 'panel.example.com' and session['config']['max_limit'] == 300
    assert "Setting MAIL_DOMAIN changed by 'admin'" in caplog.text

    res = await post(authed, '/api/admin/settings', {'reset': ['MAIL_DOMAIN', 'MAX_LIMIT']}, method='PUT')
    items = _by_key(await _json(res))
    assert items['MAIL_DOMAIN']['source'] == 'env' and settings.mail_domain == 'env.example.com'
    assert items['MAX_LIMIT']['source'] == 'default' and settings.max_limit == 1000
    assert 'Setting MAIL_DOMAIN reset by' in caplog.text


async def test_settings_validation_is_all_or_nothing(authed):
    res = await post(authed, '/api/admin/settings',
                     {'values': {'MAIL_DOMAIN': 'ok.example.com', 'MAX_LIMIT': -1, 'RETHINK_HOST': 'evil', 'NOPE': 1}},
                     method='PUT')
    assert res.status_code == 400
    body = await _json(res)
    assert body['error_code'] == 'INVALID_SETTINGS'
    assert set(body['errors']) == {'MAX_LIMIT', 'RETHINK_HOST', 'NOPE'}
    assert settings.mail_domain != 'ok.example.com'
    assert (await post(authed, '/api/admin/settings', {'values': []}, method='PUT')).status_code == 400


async def test_secret_is_write_only_and_encrypted(authed, caplog):
    caplog.set_level(logging.INFO)
    res = await post(authed, '/api/admin/settings', {'values': {'LDAP_BIND_DN_PWD': 'S3cret-bind-pw'}}, method='PUT')
    assert res.status_code == 200
    text = await res.get_data(as_text=True)
    assert 'S3cret-bind-pw' not in text
    item = _by_key(await _json(res))['LDAP_BIND_DN_PWD']
    assert item['is_set'] is True and item['value'] is None and item['source'] == 'panel'
    d, conn = await _db()
    row = await d.table('app_settings').get('LDAP_BIND_DN_PWD').run(conn)
    assert 'value' not in row and 'S3cret' not in str(row)
    assert config_store.decrypt(row['enc']) == 'S3cret-bind-pw'
    assert settings.ldap_bind_dn_pwd == 'S3cret-bind-pw'
    assert 'S3cret-bind-pw' not in caplog.text
    # an empty secret unsets it
    await post(authed, '/api/admin/settings', {'values': {'LDAP_BIND_DN_PWD': ''}}, method='PUT')
    d, conn = await _db()
    assert await d.table('app_settings').get('LDAP_BIND_DN_PWD').run(conn) is None


async def test_changing_ldap_server_needs_the_password_again(authed):
    await post(authed, '/api/admin/settings', {'values': {'LDAP_BIND_DN_PWD': 'stored-pw'}}, method='PUT')
    res = await post(authed, '/api/admin/settings', {'values': {'LDAP_CONNECT': 'ldaps://attacker.example.net'}},
                     method='PUT')
    assert res.status_code == 400 and 'LDAP_CONNECT' in (await _json(res))['errors']
    res = await post(authed, '/api/admin/settings', {'values': {'LDAP_BIND_DN': 'CN=other,DC=example,DC=com'}},
                     method='PUT')
    assert res.status_code == 400
    # with the password in the same save it is fine (and switches the login to LDAP)
    res = await post(authed, '/api/admin/settings', {'values': {'LDAP_CONNECT': 'ldaps://dc1.example.com',
                                                                'LDAP_BIND_DN_PWD': 'new-pw'}}, method='PUT')
    assert res.status_code == 200
    assert settings.ldap_connect == 'ldaps://dc1.example.com' and auth.auth_mode() == 'ldap'


async def test_undecryptable_secret_is_ignored(authed, caplog):
    d, conn = await _db()
    await d.table('app_settings').insert({'id': 'LDAP_BIND_DN_PWD', 'enc': 'gAAAAA-not-a-token'}).run(conn)
    await d.table('app_settings').insert({'id': '__revision__', 'rev': 99}, conflict='replace').run(conn)
    config_store._state['checked'] = 0
    data = await _json(await authed.get('/api/admin/settings'))
    item = _by_key(data)['LDAP_BIND_DN_PWD']
    assert item['error'] and 'set it again' in item['error'] and item['source'] != 'panel'


async def test_other_worker_sees_the_change_within_the_check_interval(authed):
    d, conn = await _db()
    await d.table('app_settings').insert({'id': 'MAIL_DOMAIN', 'value': 'from-other-worker.example.com'}).run(conn)
    await d.table('app_settings').insert({'id': '__revision__', 'rev': 7}, conflict='replace').run(conn)
    config_store._state['checked'] = 0          # the check interval has passed
    data = await _json(await authed.get('/api/session'))
    assert data['config']['mail_domain'] == 'from-other-worker.example.com'
    # a removed row goes back to env / default
    d, conn = await _db()
    await d.table('app_settings').get('MAIL_DOMAIN').delete().run(conn)
    await d.table('app_settings').get('__revision__').update({'rev': 8}).run(conn)
    config_store._state['checked'] = 0
    data = await _json(await authed.get('/api/session'))
    assert data['config']['mail_domain'] != 'from-other-worker.example.com'


async def test_import_applies_panel_values_at_the_start_of_a_run(db):
    from mlp import main, parser
    d, conn = db
    await d.table('app_settings').insert([
        {'id': 'PARSER_SUBJECT_REGEX', 'value': r'.*header\sSubject:\s?(.*)'},
        {'id': 'HIDDEN_RECIPIENTS', 'value': ['Archive@Example.com']},
        {'id': '__revision__', 'rev': 1},
    ]).run(conn)
    await main.apply_panel_settings()
    assert settings.hidden_recipients == ['archive@example.com']
    assert parser.regex_overrides['postfix']['subject'].pattern == r'.*header\sSubject:\s?(.*)'
    config_store.reset_overlay()
    parser.set_regex_overrides()
    assert 'subject' not in parser.regex_overrides['postfix']


async def test_cli_reset(authed, capsys):
    await post(authed, '/api/admin/settings', {'values': {'MAIL_DOMAIN': 'x.example.com'}}, method='PUT')
    assert await config_store.cli_reset(['MAIL_DOMAIN'])
    assert 'Reset: MAIL_DOMAIN' in capsys.readouterr().out
    assert not await config_store.cli_reset(['RETHINK_HOST'])


async def test_cli_set(authed, capsys):
    assert await config_store.cli_set(['mail_domain=x.example.com', 'HIDDEN_RECIPIENTS=a@example.com, b@example.com',
                                       'LDAP_DEFAULT_ROLE=operator'])
    out = capsys.readouterr().out
    assert 'MAIL_DOMAIN = x.example.com' in out and 'Changed:' in out
    assert settings.mail_domain == 'x.example.com'
    assert settings.hidden_recipients == ['a@example.com', 'b@example.com']
    desc = {d['key']: d for d in (await config_store.describe())['settings']}
    assert desc['MAIL_DOMAIN']['source'] == 'panel' and desc['LDAP_DEFAULT_ROLE']['value'] == 'operator'
    # all or nothing: one bad value and nothing is stored
    assert not await config_store.cli_set(['MAIL_DOMAIN=y.example.com', 'LDAP_DEFAULT_ROLE=boss'])
    out = capsys.readouterr().out
    assert 'LDAP_DEFAULT_ROLE' in out and 'Nothing was changed' in out
    assert settings.mail_domain == 'x.example.com'
    for bad in (['RETHINK_HOST=db'], ['NO_SUCH_SETTING=1'], ['MAIL_DOMAIN'], []):
        assert not await config_store.cli_set(bad)
    # KEY= empties a list
    assert await config_store.cli_set(['HIDDEN_RECIPIENTS='])
    assert settings.hidden_recipients == []


async def test_cli_set_secret_is_asked_and_never_printed(authed, capsys):
    secret = 'LDAP_BIND_DN_PWD'
    assert reg.BY_KEY[secret].secret
    asked = []
    assert await config_store.cli_set([secret], ask_secret=lambda prompt: asked.append(prompt) or 's3cret-value')
    out = capsys.readouterr().out
    assert asked and 's3cret-value' not in out and f'{secret} = (set)' in out
    desc = {d['key']: d for d in (await config_store.describe())['settings']}
    assert desc[secret]['is_set']
    # a new LDAP server with the stored password: the password must be given again in the same command
    assert not await config_store.cli_set(['LDAP_CONNECT=ldaps://dc9.example.com:636'])
    assert 'LDAP_BIND_DN_PWD' in capsys.readouterr().out
    assert await config_store.cli_set(['LDAP_CONNECT=ldaps://dc9.example.com:636', secret],
                                      ask_secret=lambda prompt: 's3cret-value')


# --- roles --------------------------------------------------------------------------------------

ADMIN_CALLS = [
    ('GET', '/api/admin/settings', None), ('PUT', '/api/admin/settings', {'values': {'MAIL_DOMAIN': 'x'}}),
    ('GET', '/api/admin/access', None), ('PUT', '/api/admin/access/op.user', {'servers': None}),
    ('DELETE', '/api/admin/access/op.user', None), ('PUT', '/api/admin/servers', {'admin_only': ['mx09']}),
    ('POST', '/api/admin/ldap-test', {'login': 'jdoe'}), ('GET', '/api/users', None),
    ('POST', '/api/users', {'login': 'new.user', 'password': 'password123'}),
    ('DELETE', '/api/users/admin', None), ('PUT', '/api/users/admin', {'password': 'password999'}),
]


@pytest.mark.parametrize('method,path,body', ADMIN_CALLS)
async def test_operator_cannot_administer(app, user, method, path, body):
    c = await _client_for(app, await _operator())
    res = await (c.get(path) if method == 'GET' else post(c, path, body, method=method))
    assert res.status_code == 403, (method, path)
    assert (await _json(res))['error_code'] == 'FORBIDDEN'
    assert settings.mail_domain != 'x'


@pytest.mark.parametrize('method,path,body', [c for c in ADMIN_CALLS[:7] if c[0] != 'GET'])
async def test_admin_changes_need_csrf_header(authed, method, path, body):
    res = await authed.open(path, method=method, json=body)        # no X-Requested-With
    assert res.status_code == 403 and (await _json(res))['error_code'] == 'CSRF_FAILED'
    assert settings.mail_domain != 'x' and settings.admin_only_servers in (None, [])


@pytest.mark.parametrize('method,path,body', ADMIN_CALLS[:7])
async def test_admin_endpoints_need_login(client, user, method, path, body):
    res = await (client.get(path) if method == 'GET' else post(client, path, body, method=method))
    assert res.status_code == 401


async def test_operator_session_and_own_password(app, user):
    c = await _client_for(app, await _operator())
    data = await _json(await c.get('/api/session'))
    assert data['role'] == 'operator' and data['servers'] is None
    assert (await post(c, '/api/users/op.user', {'password': 'new-password1'}, method='PUT')).status_code == 200
    assert (await post(c, '/api/users/op.user', {'role': 'admin'}, method='PUT')).status_code == 403
    assert access.local_role(await access.get_row('local', 'op.user')) == 'operator'   # password change kept the role


async def test_roles_and_last_admin(authed):
    res = await post(authed, '/api/users', {'login': 'boss', 'password': 'password123', 'role': 'admin'})
    assert res.status_code == 201 and (await _json(res))['role'] == 'admin'
    assert (await post(authed, '/api/users', {'login': 'x.y', 'password': 'password123', 'role': 'root'})).status_code == 400
    assert (await post(authed, '/api/users/boss', {'role': 'operator'}, method='PUT')).status_code == 200
    # admin is the last admin now
    res = await post(authed, '/api/users/admin', {'role': 'operator'}, method='PUT')
    assert res.status_code == 409 and (await _json(res))['error_code'] == 'LAST_ADMIN'
    await auth.create_user('third', 'password123')      # no access row: a 2.7 account = admin
    assert (await post(authed, '/api/users/third', method='DELETE')).status_code == 204
    res = await post(authed, '/api/users/admin', method='DELETE')
    assert res.status_code == 409 and (await _json(res))['error_code'] == 'LAST_ADMIN'
    # role change applies to the running session of that user at once
    c = await _client_for(authed.app, 'boss')
    assert (await c.get('/api/admin/settings')).status_code == 403
    await post(authed, '/api/users/boss', {'role': 'admin'}, method='PUT')
    assert (await c.get('/api/admin/settings')).status_code == 200


async def test_existing_accounts_stay_admins(client, db):
    await auth.create_user('legacy', 'password123')
    res = await login(client, 'legacy', 'password123')
    assert (await _json(res))['role'] == 'admin'


# --- per-server access --------------------------------------------------------------------------

EXTRA_DOC = {   # the message of mx08:25CF61E7BCF as seen on mx09 (same Message-ID)
    'id': 'mx09:77BB', 'queue_id': '77BB', 'host': 'mx09', 'service': 'secret-proxy-tenant-x',
    'timestamp': datetime(2026, 10, 27, 8, 0, 5, tzinfo=timezone.utc),
    'first_attempt': datetime(2026, 10, 27, 8, 0, 5, tzinfo=timezone.utc),
    'last_attempt': datetime(2026, 10, 27, 8, 0, 6, tzinfo=timezone.utc),
    'mail_from': 'hidden.sender@example.net', 'mail_to': 'hidden.rcpt@example.net', 'subject': 'hidden',
    'message_id': '<m3@example.com>', 'status': {'code': 'sent', 'message': 'ok'},
    'relay': {'host': 'hidden-relay.example.net', 'ip': '192.0.2.99', 'port': 25},
    'recipients': [{'to': 'hidden.rcpt@example.net', 'status': {'code': 'sent', 'message': 'ok'},
                    'relay': {'host': 'hidden-relay.example.net', 'ip': '192.0.2.99', 'port': 25}}],
    'lines': [],
}
HIDDEN = ('mx09', 'hidden.sender@example.net', 'hidden.rcpt@example.net', 'hidden-relay', 'secret-proxy',
          'alice@example.com', 'gina@example.org')    # alice/gina: only in the mx09 fixture document


@pytest_asyncio.fixture
async def restricted(app, user, db):
    d, conn = await _db()
    await d.table('sent_mail').insert(EXTRA_DOC).run(conn)
    return await _client_for(app, await _operator(servers=['mx08']))


FLOWS_WINDOW = '/api/flows?timestamp__gt=2026-10-20T00:00:00Z&timestamp__lt=2026-11-01T00:00:00Z'


@pytest.mark.parametrize('path', [
    '/api/emails?limit=100', '/api/emails?host__eq=mx09', '/api/emails?mail_from=hidden',
    '/api/emails?order=host&order_dir=desc', '/api/emails?timestamp__gt=2026-10-01T00:00:00Z&order=timestamp',
    '/api/facets', '/api/stats?statuses=bounced', '/api/stats?statuses=sent', '/api/stats?top_senders=1',
    '/api/stats?top_recipients=1', '/api/stats?top_relays=1', '/api/stats?by_host=1',
    '/api/stats?timeline=1&bucket=day', '/api/related/mx08:25CF61E7BCF', '/api/session',
    '/api/emails?unique=1&limit=100', '/api/emails?unique=1&order=timestamp&order_dir=asc',
    '/api/stats?by_host=1&unique=1',
    '/api/flows', FLOWS_WINDOW, FLOWS_WINDOW + '&host__eq=mx09',
])
async def test_restricted_user_never_sees_a_hidden_server(restricted, path):
    res = await restricted.get(path)
    assert res.status_code == 200, await res.get_data(as_text=True)
    text = await res.get_data(as_text=True)
    for word in HIDDEN:
        assert word not in text, (path, word)


V1_WINDOW = 'timestamp__gt=2026-10-01T00:00:00Z&timestamp__lt=2026-11-01T00:00:00Z'
TOOL_WINDOW = {'since': '2026-10-01T00:00:00Z', 'until': '2026-11-01T00:00:00Z'}


@pytest_asyncio.fixture
async def restricted_token(restricted, monkeypatch):
    """An API token (api + mcp) of the operator limited to mx08 (2.10)."""
    from mlp import tokens
    monkeypatch.setattr(settings, 'api_enabled', True)
    monkeypatch.setattr(settings, 'mcp_enabled', True)
    tokens.rate_limiter.reset()
    value, _ = await tokens.create('local', 'op.user', {'name': 't', 'scopes': ['api', 'mcp'], 'expires_days': 1},
                                   access.scope_for('operator', ['mx08']), 'test')
    return value


@pytest.mark.parametrize('path', [
    '/api/v1/me', '/api/v1/servers', '/api/v1/facets', f'/api/v1/messages?{V1_WINDOW}&limit=100',
    f'/api/v1/messages?{V1_WINDOW}&host__eq=mx09', f'/api/v1/messages?{V1_WINDOW}&unique=1',
    '/api/v1/messages/mx08:25CF61E7BCF/thread', f'/api/v1/stats/summary?{V1_WINDOW}',
    f'/api/v1/stats/timeline?{V1_WINDOW}', f'/api/v1/stats/top-senders?{V1_WINDOW}',
    f'/api/v1/stats/top-recipients?{V1_WINDOW}', f'/api/v1/stats/top-relays?{V1_WINDOW}',
    f'/api/v1/stats/by-host?{V1_WINDOW}', f'/api/v1/stats/delivery-problems?{V1_WINDOW}&statuses=deferred,bounced,reject',
    f'/api/v1/stats/campaigns?{V1_WINDOW}&min_count=1', f'/api/v1/flows?{V1_WINDOW}',
    f'/api/v1/stats/delivery-problems?{V1_WINDOW}&group_by=host&statuses=sent,bounced',
])
async def test_restricted_token_never_sees_a_hidden_server(restricted, restricted_token, path):
    res = await restricted.get(path, headers={'Authorization': f'Bearer {restricted_token}'})
    assert res.status_code == 200, await res.get_data(as_text=True)
    text = await res.get_data(as_text=True)
    for word in HIDDEN:
        assert word not in text, (path, word)


@pytest.mark.parametrize('tool,args', [
    ('whoami', {}), ('list_servers', {}), ('search_messages', {**TOOL_WINDOW, 'limit': 50}),
    ('search_messages', {**TOOL_WINDOW, 'filters': {'host__eq': 'mx09'}}),
    ('get_message_route', {'id': 'mx08:25CF61E7BCF'}), ('get_message', {'id': 'mx08:25CF61E7BCF'}),
    ('delivery_problems', {**TOOL_WINDOW, 'group_by': 'host', 'statuses': ['sent', 'bounced']}),
    ('top_talkers', {**TOOL_WINDOW, 'kind': 'senders'}), ('top_talkers', {**TOOL_WINDOW, 'kind': 'recipients'}),
    ('top_talkers', {**TOOL_WINDOW, 'kind': 'relays'}), ('traffic_stats', {**TOOL_WINDOW, 'bucket': 'day'}),
    ('spam_campaigns', {**TOOL_WINDOW, 'min_count': 1}), ('mail_flows', TOOL_WINDOW),
])
async def test_restricted_token_mcp_never_sees_a_hidden_server(restricted, restricted_token, tool, args):
    res = await restricted.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                              'params': {'name': tool, 'arguments': args}},
                                headers={'Authorization': f'Bearer {restricted_token}'})
    assert res.status_code == 200
    text = await res.get_data(as_text=True)
    assert '"isError": false' in text, text
    for word in HIDDEN:
        assert word not in text, (tool, word)


async def test_restricted_token_hidden_documents_do_not_exist(restricted, restricted_token):
    h = {'Authorization': f'Bearer {restricted_token}'}
    for doc_id in ('mx09:99AA', 'mx09:77BB', 'AAA111'):
        assert (await restricted.get(f'/api/v1/messages/{doc_id}', headers=h)).status_code == 404
        assert (await restricted.get(f'/api/v1/messages/{doc_id}/thread', headers=h)).status_code == 404
        res = await restricted.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'get_message', 'arguments': {'id': doc_id}}}, headers=h)
        assert (await res.get_json())['result']['isError'] is True
    body = await (await restricted.get(f'/api/v1/messages?{V1_WINDOW}&limit=100', headers=h)).get_json()
    assert sorted(d['id'] for d in body['items']) == ['mx08:25CF61E7BCF', 'mx08:CC33']


async def test_restricted_user_results(restricted, authed):
    body = await _json(await restricted.get('/api/emails?limit=100'))
    assert sorted(d['id'] for d in body['result']) == ['mx08:25CF61E7BCF', 'mx08:CC33'] and body['count'] == 2
    assert (await _json(await restricted.get('/api/stats?statuses=bounced'))) == {'bounced': 0}
    assert (await _json(await restricted.get('/api/stats?by_host=1')))[0]['host'] == 'mx08'
    facets = await _json(await restricted.get('/api/facets'))
    assert facets['hosts'] == ['mx08'] and set(facets['services']) == {'smtpd', 'submission'}
    assert (await _json(await restricted.get('/api/session')))['servers'] == ['mx08']
    for doc_id in ('mx09:99AA', 'mx09:77BB', 'AAA111'):        # other server, legacy document without a host
        res = await restricted.get(f'/api/emails/{doc_id}')
        assert res.status_code == 404 and (await _json(res))['error_code'] == 'NOT_FOUND'
        assert (await restricted.get(f'/api/related/{doc_id}')).status_code == 404
    assert (await restricted.get('/api/emails/mx08:CC33')).status_code == 200
    # the flows of the same window: the admin's graph has mx09, the restricted user's has not
    assert 'mx09' in await (await authed.get(FLOWS_WINDOW)).get_data(as_text=True)
    assert 'mx09' not in await (await restricted.get(FLOWS_WINDOW)).get_data(as_text=True)
    # the admin sees everything, related across servers included
    related = await _json(await authed.get('/api/related/mx08:25CF61E7BCF'))
    assert [x['id'] for x in related['result']] == ['mx09:77BB']
    assert (await _json(await authed.get('/api/emails?limit=100')))['count'] == 6


async def test_admin_only_servers_and_default_access(authed, app):
    d, conn = await _db()
    await d.table('sent_mail').insert(EXTRA_DOC).run(conn)
    res = await post(authed, '/api/admin/servers', {'admin_only': ['mx09']}, method='PUT')
    assert res.status_code == 200
    body = await _json(res)
    assert {s['host']: s['admin_only'] for s in body['servers']} == {'mx08': False, 'mx09': True}
    op = await _client_for(app, await _operator())                       # no own entry: default = all
    ids = sorted(x['id'] for x in (await _json(await op.get('/api/emails?limit=100')))['result'])
    assert ids == ['AAA111', 'BBB222', 'mx08:25CF61E7BCF', 'mx08:CC33']   # host-less legacy documents too
    assert (await op.get('/api/emails/mx09:99AA')).status_code == 404
    assert 'mx09' not in await (await op.get('/api/session')).get_data(as_text=True)
    assert (await _json(await authed.get('/api/emails?limit=100')))['count'] == 6
    # an explicit list cannot open an admin-only server
    await post(authed, '/api/admin/access/op.user', {'servers': ['mx08', 'mx09']}, method='PUT')
    assert (await _json(await op.get('/api/facets')))['hosts'] == ['mx08']
    # default "none": operators without an own entry see nothing
    await post(authed, '/api/admin/access/op.user', method='DELETE')
    await post(authed, '/api/admin/servers', {'default_access': 'none'}, method='PUT')
    assert (await _json(await op.get('/api/emails')))['count'] == 0
    assert (await _json(await op.get('/api/session')))['servers'] == []
    assert (await _json(await op.get('/api/stats?statuses=sent'))) == {'sent': 0}


async def test_access_api(authed, db):
    await _operator()
    res = await post(authed, '/api/admin/access/op.user', {'servers': ['mx08']}, method='PUT')
    assert res.status_code == 200
    data = await _json(await authed.get('/api/admin/access'))
    users = {u['login']: u for u in data['users']}
    assert users['op.user']['servers'] == ['mx08'] and users['op.user']['role'] == 'operator'
    assert users['admin']['default'] is True and users['admin']['role'] == 'admin'
    assert {s['host'] for s in data['servers']} == {'mx08', 'mx09'}
    assert (await post(authed, '/api/admin/access/ghost', {'servers': None}, method='PUT')).status_code == 404
    assert (await post(authed, '/api/admin/access/op.user', {'servers': 'all'}, method='PUT')).status_code == 400
    assert (await post(authed, '/api/admin/access/op.user', {'servers': ['bad host']}, method='PUT')).status_code == 400
    assert (await post(authed, '/api/admin/access/op.user', method='DELETE')).status_code == 204
    assert access.row_servers(await access.get_row('local', 'op.user')) is access.DEFAULT
    assert access.local_role(await access.get_row('local', 'op.user')) == 'operator'


async def test_anonymous_request_has_no_servers(client, db):
    from mlp import queries
    seen = {}

    @client.app.after_request
    async def _probe(resp):
        seen['scope'] = queries.host_scope()
        return resp
    await client.get('/api/process_check')
    assert seen['scope'] is queries.NO_SERVERS


async def test_threads_count_only_visible_entries(app, user, db, authed):
    """
    The same mail on mx09 (hidden for the operator) first, then on mx08: the stored thread says 2 entries and that the
    mx08 entry is not the first. The operator sees a thread of one entry that opens itself - in the list with and
    without unique=1, in the details, in related and in the counts.
    """
    d, conn = await _db()
    earlier = dict(EXTRA_DOC, timestamp=datetime(2026, 10, 27, 7, 0, tzinfo=timezone.utc))
    await d.table('sent_mail').insert(earlier).run(conn)
    await d.table('sent_mail').index_wait().run(conn)
    await threads.backfill()
    op = await _client_for(app, await _operator(servers=['mx08']))

    admin_list = await _json(await authed.get('/api/emails?unique=1&limit=100'))
    by_id = {x['id']: x for x in admin_list['result']}
    assert 'mx08:25CF61E7BCF' not in by_id and by_id['mx09:77BB']['thread_size'] == 2

    for path in ('/api/emails?unique=1&limit=100', '/api/emails?unique=1&order=timestamp&order_dir=desc',
                 '/api/emails?unique=1&mail_from=dms', '/api/emails?limit=100'):
        body = await _json(await op.get(path))
        doc = next(x for x in body['result'] if x['id'] == 'mx08:25CF61E7BCF')
        assert doc['thread_size'] == 1 and doc['thread_first'] is True, path
    unique = await _json(await op.get('/api/emails?unique=1&limit=100'))
    assert unique['count'] == 2 == len(unique['result'])
    assert (await _json(await op.get('/api/stats?by_host=1&unique=1')))[0]['count'] == 2
    detail = await _json(await op.get('/api/emails/mx08:25CF61E7BCF'))
    assert detail['thread_size'] == 1 and detail['thread_first'] is True
    related = await _json(await op.get('/api/related/mx08:25CF61E7BCF'))
    assert related['result'] == [] and related['total'] == 0
    # the admin keeps the stored values
    detail = await _json(await authed.get('/api/emails/mx08:25CF61E7BCF'))
    assert detail['thread_size'] == 2 and detail['thread_first'] is False
