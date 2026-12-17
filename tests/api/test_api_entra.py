"""
Microsoft Entra ID sign-in (2.11) against a fake Microsoft: a fake token endpoint (client credentials and authorization
codes, PKCE S256 checked), a JWKS with an RSA key generated here, and fake Graph users and groups (nested membership).
Real Entra ID behaviour is not verifiable here: check it with ``run.sh entratest <upn>`` or the panel check.
"""
import base64
import hashlib
import hmac
import json
import time
import urllib.parse

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from api.api_helpers import CSRF, login, post
from mlp import access, auth, config_store, core, entra, settings, tokens
from mlp.queries import UNRESTRICTED


@pytest.fixture(autouse=True)
def _fresh_start_limit():
    from mlp import entra_views
    entra_views._starts.reset()
    yield
    entra_views._starts.reset()

pytestmark = pytest.mark.asyncio

TENANT = '00000000-0000-0000-0000-000000000001'
CLIENT = '00000000-0000-0000-0000-000000000002'
OTHER_TENANT = '00000000-0000-0000-0000-000000000009'
SECRET = 'fake-client-secret-value'
ADMINS = '00000000-0000-0000-0000-0000000000a1'
OPERATORS = '00000000-0000-0000-0000-0000000000a2'
HELPDESK = '00000000-0000-0000-0000-0000000000a3'      # member of OPERATORS (nested)
DECOY = '00000000-0000-0000-0000-0000000000a4'
ANNA = '00000000-0000-0000-0000-000000000101'          # admin
OTTO = '00000000-0000-0000-0000-000000000102'          # operator
NINA = '00000000-0000-0000-0000-000000000103'          # operator through HELPDESK only
BOB = '00000000-0000-0000-0000-000000000104'           # in no group
DORA = '00000000-0000-0000-0000-000000000105'          # admin, account disabled
CALLBACK = 'http://localhost/api/auth/entra/callback'

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY2 = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def jwk(key, kid):
    n = key.public_key().public_numbers()
    return {'kty': 'RSA', 'use': 'sig', 'kid': kid, 'n': b64(n.n.to_bytes((n.n.bit_length() + 7) // 8, 'big')),
            'e': b64(n.e.to_bytes(3, 'big'))}


def sign(claims: dict, key=KEY, kid='k1', alg='RS256', header_extra=None) -> str:
    header = {'typ': 'JWT', 'alg': alg, 'kid': kid, **(header_extra or {})}
    head = b64(json.dumps(header).encode()) + '.' + b64(json.dumps(claims).encode())
    if alg == 'RS256':
        sig = key.sign(head.encode('ascii'), padding.PKCS1v15(), hashes.SHA256())
    elif alg == 'HS256':        # the classic confusion attack: the public key used as an HMAC secret
        pem = KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        sig = hmac.new(pem, head.encode('ascii'), hashlib.sha256).digest()
    else:
        sig = b''
    return head + '.' + b64(sig)


class FakeMicrosoft:
    def __init__(self):
        self.users = {
            ANNA: {'upn': 'anna@example.com', 'enabled': True, 'groups': {ADMINS}},
            OTTO: {'upn': 'otto@example.com', 'enabled': True, 'groups': {OPERATORS}},
            NINA: {'upn': 'nina@example.com', 'enabled': True, 'groups': {HELPDESK}},
            BOB: {'upn': 'bob@example.com', 'enabled': True, 'groups': {DECOY}},
            DORA: {'upn': 'dora@example.com', 'enabled': False, 'groups': {ADMINS}},
        }
        self.groups = {ADMINS: 'MLP Admins', OPERATORS: 'MLP Operators', HELPDESK: 'Helpdesk', DECOY: 'MLP Admins old'}
        self.parents = {HELPDESK: {OPERATORS}}
        self.keys = [jwk(KEY, 'k1')]
        self.codes = {}
        self.down = False           # network failure for Graph
        self.graph_status = None    # e.g. 403 for every Graph call
        self.calls = []
        self.app_tokens = 0

    # --- the authorization step a browser would do at Microsoft ---------------------------------------
    def issue_code(self, location: str, user_oid: str, token=None, **claims) -> str:
        """Pretend the user signed in at Microsoft: returns the callback query for the authorize URL ``location``."""
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))
        code = f'code-{len(self.codes)}'
        self.codes[code] = {'challenge': q['code_challenge'], 'redirect_uri': q['redirect_uri'], 'nonce': q['nonce'],
                            'oid': user_oid, 'claims': claims, 'token': token}
        return urllib.parse.urlencode({'code': code, 'state': q['state']})

    def id_token(self, oid, nonce, claims):
        now = int(time.time())
        base = {'aud': CLIENT, 'iss': f'https://login.microsoftonline.com/{TENANT}/v2.0', 'tid': TENANT,
                'iat': now, 'nbf': now, 'exp': now + 3600, 'nonce': nonce, 'oid': oid, 'sub': 'pairwise-' + oid[-3:],
                'ver': '2.0', 'preferred_username': self.users.get(oid, {}).get('upn', 'x@example.com')}
        base.update(claims)
        return {k: v for k, v in base.items() if v is not None}

    # --- transport ----------------------------------------------------------------------------------
    def __call__(self, method, url, data, headers):
        self.calls.append((method, url))
        u = urllib.parse.urlsplit(url)
        if u.netloc == 'login.microsoftonline.com':
            return self.login(method, u, data)
        if u.netloc == 'graph.microsoft.com':
            if self.down:
                raise entra.EntraError('unreachable', 'graph.microsoft.com not reachable (fake)')
            if headers.get('Authorization') != 'Bearer app-token':
                return self.resp(401, {'error': {'code': 'InvalidAuthenticationToken', 'message': 'no'}})
            if self.graph_status:
                return self.resp(self.graph_status, {'error': {'code': 'Authorization_RequestDenied',
                                                               'message': 'Insufficient privileges.'}})
            return self.graph(method, u, data)
        raise AssertionError(f'unexpected request to {url}')

    @staticmethod
    def resp(status, body):
        return entra.Response(status, {}, json.dumps(body).encode())

    def login(self, method, u, data):
        if u.path == f'/{TENANT}/discovery/v2.0/keys':
            return self.resp(200, {'keys': self.keys})
        if u.path == f'/{TENANT}/v2.0/.well-known/openid-configuration':
            base = f'https://login.microsoftonline.com/{TENANT}'
            return self.resp(200, {'issuer': base + '/v2.0', 'authorization_endpoint': base + '/oauth2/v2.0/authorize',
                                   'token_endpoint': base + '/oauth2/v2.0/token',
                                   'jwks_uri': base + '/discovery/v2.0/keys'})
        assert method == 'POST' and u.path == f'/{TENANT}/oauth2/v2.0/token', u.path
        form = dict(urllib.parse.parse_qsl(data.decode()))
        if form.get('client_id') != CLIENT or form.get('client_secret') != SECRET:
            return self.resp(401, {'error': 'invalid_client', 'error_description': 'AADSTS7000215: Invalid client '
                                   'secret provided.\r\nTrace ID: 1234'})
        if form['grant_type'] == 'client_credentials':
            assert form['scope'] == 'https://graph.microsoft.com/.default'
            self.app_tokens += 1
            return self.resp(200, {'access_token': 'app-token', 'expires_in': 3599, 'token_type': 'Bearer'})
        assert form['grant_type'] == 'authorization_code'
        c = self.codes.pop(form.get('code'), None)
        verifier = form.get('code_verifier', '')
        challenge = b64(hashlib.sha256(verifier.encode('ascii')).digest())
        if c is None or c['challenge'] != challenge or c['redirect_uri'] != form.get('redirect_uri') \
                or 'openid' not in form.get('scope', ''):
            return self.resp(400, {'error': 'invalid_grant', 'error_description': 'AADSTS70008: bad code'})
        token = c['token'] or sign(self.id_token(c['oid'], c['nonce'], c['claims']))
        if callable(token):
            token = token(self.id_token(c['oid'], c['nonce'], c['claims']))
        return self.resp(200, {'id_token': token, 'access_token': 'user-token', 'token_type': 'Bearer'})

    def transitive(self, oid):
        seen, todo = set(), list(self.users[oid]['groups'])
        while todo:
            g = todo.pop()
            if g not in seen:
                seen.add(g)
                todo.extend(self.parents.get(g, ()))
        return seen

    def find_user(self, ref):
        ref = urllib.parse.unquote(ref).lower()
        for oid, u in self.users.items():
            if oid == ref or u['upn'] == ref:
                return oid, u
        return None, None

    def graph(self, method, u, data):
        parts = u.path.split('/')
        q = dict(urllib.parse.parse_qsl(u.query))
        if parts[2] == 'users':
            oid, user = self.find_user(parts[3])
            if user is None:
                return self.resp(404, {'error': {'code': 'Request_ResourceNotFound', 'message': 'gone'}})
            if len(parts) == 5 and parts[4] == 'checkMemberGroups':
                ids = json.loads(data)['groupIds']
                assert len(ids) <= 20
                return self.resp(200, {'value': [g for g in ids if g in self.transitive(oid)]})
            assert 'accountEnabled' in q.get('$select', '') or q.get('$select') == 'id,userPrincipalName'
            out = {'id': oid, 'userPrincipalName': user['upn']}
            if 'accountEnabled' in q['$select']:
                out['accountEnabled'] = user['enabled']
            return self.resp(200, out)
        if parts[2] == 'groups' and len(parts) == 4:
            if parts[3] not in self.groups:
                return self.resp(404, {'error': {'code': 'Request_ResourceNotFound', 'message': 'gone'}})
            return self.resp(200, {'id': parts[3], 'displayName': self.groups[parts[3]]})
        if parts[2] == 'groups':
            name = q['$filter'].split("eq '", 1)[1][:-1].replace("''", "'")
            return self.resp(200, {'value': [{'id': i, 'displayName': n} for i, n in self.groups.items() if n == name]})
        raise AssertionError(u.path)


@pytest.fixture
def ms(monkeypatch):
    fake = FakeMicrosoft()
    monkeypatch.setattr(entra, 'transport', fake)
    for k, v in (('auth_mode', 'entra'), ('entra_tenant_id', TENANT), ('entra_client_id', CLIENT),
                 ('entra_client_secret', SECRET), ('entra_redirect_uri', ''), ('entra_admin_group', ADMINS),
                 ('entra_operator_group', 'MLP Operators'), ('entra_default_role', 'none'),
                 ('role_recheck_minutes', 15)):
        monkeypatch.setattr(settings, k, v)
    entra.clear_caches()
    tokens.clear_role_cache()
    yield fake
    entra.clear_caches()
    tokens.clear_role_cache()


async def start(client, next_path=None):
    url = '/api/auth/entra/start' + (f'?next={urllib.parse.quote(next_path)}' if next_path else '')
    res = await client.get(url)
    assert res.status_code == 302, await res.get_data(as_text=True)
    return res.headers['Location']


async def sign_in(client, ms, user_oid, next_path=None, **kw):
    location = await start(client, next_path)
    if not location.startswith('https://login.microsoftonline.com/'):
        return location
    query = ms.issue_code(location, user_oid, **kw)
    res = await client.get('/api/auth/entra/callback?' + query)
    assert res.status_code == 302
    return res.headers['Location']


async def flows(fn):
    """Run ``fn(table)`` on a fresh connection (requests release theirs)."""
    d, conn, _ = await core.get_rethink()
    return await fn(d.table('entra_flows')).run(conn)


async def flows_count():
    return await flows(lambda t: t.count())


async def session_of(client):
    return await (await client.get('/api/session')).get_json()


def error_of(location):
    assert location.startswith('/login?'), location
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query)).get('error')


# --- the flow --------------------------------------------------------------------------------------

async def test_start_redirects_to_microsoft_with_pkce(app, ms, db):
    location = await start(app.test_client(), '/search?q=1')
    u = urllib.parse.urlsplit(location)
    assert f'{u.scheme}://{u.netloc}{u.path}' == f'https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize'
    q = dict(urllib.parse.parse_qsl(u.query))
    assert q['client_id'] == CLIENT and q['response_type'] == 'code' and q['response_mode'] == 'query'
    assert q['scope'] == 'openid profile email' and q['redirect_uri'] == CALLBACK
    assert q['code_challenge_method'] == 'S256' and len(q['code_challenge']) == 43
    assert len(q['state']) >= 40 and len(q['nonce']) >= 40
    rows = await flows(lambda t: t.coerce_to('array'))
    assert len(rows) == 1
    row = rows[0]
    # the state itself is not stored; the verifier never leaves the server
    assert row['id'] == entra.state_id(q['state']) and q['state'] not in json.dumps(row, default=str)
    assert row['verifier'] not in location and 43 <= len(row['verifier']) <= 128
    assert b64(hashlib.sha256(row['verifier'].encode()).digest()) == q['code_challenge']
    assert row['next'] == '/search?q=1' and row['redirect_uri'] == CALLBACK


async def test_admin_signs_in(app, ms, db):
    c = app.test_client()
    assert await sign_in(c, ms, ANNA, '/search?q=1') == '/search?q=1'
    s = await session_of(c)
    assert s['authenticated'] and s['login'] == 'anna@example.com' and s['auth_mode'] == 'entra'
    assert s['role'] == 'admin'
    assert (await c.get('/api/admin/settings')).status_code == 200
    row = await access.get_row('entra', ANNA)
    assert row['id'] == f'entra:{ANNA}' and row['oid'] == ANNA and row['login'] == 'anna@example.com'
    assert row['role'] == 'admin' and row.get('last_login')
    assert await flows_count() == 0       # consumed


async def test_operator_by_group_name_and_nested_group(app, ms, db):
    for oid in (OTTO, NINA):
        c = app.test_client()
        assert await sign_in(c, ms, oid) == '/'
        s = await session_of(c)
        assert s['role'] == 'operator', oid
        assert (await c.get('/api/admin/settings')).status_code == 403


async def test_default_role(app, ms, db, monkeypatch):
    c = app.test_client()
    assert error_of(await sign_in(c, ms, BOB)) == 'NO_ROLE'
    assert not (await session_of(c))['authenticated']
    monkeypatch.setattr(settings, 'entra_default_role', 'operator')
    assert await sign_in(c, ms, BOB) == '/'
    assert (await session_of(c))['role'] == 'operator'


async def test_disabled_and_deleted_users_have_no_role(app, ms, db):
    c = app.test_client()
    assert error_of(await sign_in(c, ms, DORA)) == 'NO_ROLE'
    gone = '00000000-0000-0000-0000-000000000199'
    assert error_of(await sign_in(c, ms, gone)) == 'NO_ROLE'
    assert not (await session_of(c))['authenticated']


async def test_another_tab_does_not_end_a_pending_sign_in(app, ms, db):
    c = app.test_client()
    location = await start(c)
    assert not (await session_of(c))['authenticated']        # e.g. another MLP tab loading meanwhile
    res = await c.get('/api/auth/entra/callback?' + ms.issue_code(location, ANNA))
    assert res.headers['Location'] == '/'


async def test_the_flow_survives_another_worker(app, ms, db):
    """Nothing of a pending sign-in lives in the process: clear every cache between start and callback."""
    c = app.test_client()
    location = await start(c)
    entra.clear_caches()
    query = ms.issue_code(location, ANNA)
    res = await c.get('/api/auth/entra/callback?' + query)
    assert res.headers['Location'] == '/'
    assert (await session_of(c))['role'] == 'admin'


async def test_path_prefix(make_app, ms, db):
    app = make_app('/mlp')
    c = app.test_client()
    location = (await c.get('/mlp/api/auth/entra/start?next=/flows')).headers['Location']
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))
    assert q['redirect_uri'] == 'http://localhost/mlp/api/auth/entra/callback'
    res = await c.get('/mlp/api/auth/entra/callback?' + ms.issue_code(location, ANNA))
    assert res.headers['Location'] == '/mlp/flows'


async def test_configured_redirect_uri_is_used_at_redemption(app, ms, db, monkeypatch):
    monkeypatch.setattr(settings, 'entra_redirect_uri', 'https://mlp.example.com/api/auth/entra/callback')
    c = app.test_client()
    location = await start(c)
    assert dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))['redirect_uri'] == \
        'https://mlp.example.com/api/auth/entra/callback'
    # changed meanwhile: the stored value is sent (the fake refuses any other)
    monkeypatch.setattr(settings, 'entra_redirect_uri', 'https://other.example.com/api/auth/entra/callback')
    res = await c.get('/api/auth/entra/callback?' + ms.issue_code(location, ANNA))
    assert res.headers['Location'] == '/'


async def test_forwarded_proto_only_from_trusted_proxies(app, ms, db, monkeypatch):
    c = app.test_client()
    res = await c.get('/api/auth/entra/start', headers={'X-Forwarded-Proto': 'https'})
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(res.headers['Location']).query))
    assert q['redirect_uri'] == CALLBACK        # the test client is not a trusted proxy


async def test_pkce_verifier_is_checked(app, ms, db):
    c = app.test_client()
    location = await start(c)
    await flows(lambda t: t.update({'verifier': 'x' * 86}))
    res = await c.get('/api/auth/entra/callback?' + ms.issue_code(location, ANNA))
    assert error_of(res.headers['Location']) == 'ENTRA_ERROR'
    assert not (await session_of(c))['authenticated']


# --- state ---------------------------------------------------------------------------------------

async def test_state_is_single_use_and_bound_to_the_browser(app, ms, db):
    c = app.test_client()
    location = await start(c)
    query = ms.issue_code(location, ANNA)
    # another browser (no cookie) cannot finish it
    other = app.test_client()
    res = await other.get('/api/auth/entra/callback?' + query)
    assert error_of(res.headers['Location']) == 'ENTRA_STATE_INVALID'
    assert not (await session_of(other))['authenticated']
    res = await c.get('/api/auth/entra/callback?' + query)
    assert res.headers['Location'] == '/'
    # the same state again from the same browser (replay)
    res = await c.get('/api/auth/entra/callback?' + query)
    assert error_of(res.headers['Location']) == 'ENTRA_STATE_INVALID'


async def test_flow_row_is_taken_once(app, ms, db):
    async with app.app_context():
        state, _ = await entra.create_flow('/', CALLBACK)
        first, second = await entra.take_flow(state), await entra.take_flow(state)
    assert first['redirect_uri'] == CALLBACK and second is None


async def test_state_missing_unknown_or_expired(app, ms, db):
    c = app.test_client()
    res = await c.get('/api/auth/entra/callback?code=abc')
    assert error_of(res.headers['Location']) == 'ENTRA_STATE_INVALID'
    res = await c.get('/api/auth/entra/callback?code=abc&state=forged')
    assert error_of(res.headers['Location']) == 'ENTRA_STATE_INVALID'
    location = await start(c, '/flows')
    await flows(lambda t: t.update({'created': time.time() - entra.FLOW_TTL - 5}))
    res = await c.get('/api/auth/entra/callback?' + ms.issue_code(location, ANNA))
    assert error_of(res.headers['Location']) == 'ENTRA_STATE_EXPIRED'
    assert 'next=%2Fflows' in res.headers['Location']


async def test_old_flows_are_purged_and_capped(app, ms, db, monkeypatch):
    c = app.test_client()
    await flows(lambda t: t.insert([{'id': f'old{i}', 'created': time.time() - 3600} for i in range(3)]))
    await start(c)
    assert await flows(lambda t: t.count()) == 1
    monkeypatch.setattr(entra, 'MAX_FLOWS', 1)
    res = await c.get('/api/auth/entra/start')
    assert error_of(res.headers['Location']) == 'ENTRA_BUSY'


async def test_one_address_cannot_fill_the_pending_sign_ins(app, ms, db, monkeypatch):
    """Without a limit per address anyone on the network could block every sign-in for FLOW_TTL."""
    monkeypatch.setattr(entra, 'MAX_STARTS_PER_IP', 3)
    from mlp import entra_views
    monkeypatch.setattr(entra_views, '_starts', entra_views.LoginThrottle(3, 3, entra.FLOW_TTL))
    c = app.test_client()
    for _ in range(3):
        assert 'login.microsoftonline.com' in (await c.get('/api/auth/entra/start')).headers['Location']
    res = await c.get('/api/auth/entra/start')
    assert error_of(res.headers['Location']) == 'ENTRA_BUSY'
    assert await flows(lambda t: t.count()) == 3           # the refused start stored nothing


async def test_tenant_change_during_the_flow(app, ms, db, monkeypatch):
    c = app.test_client()
    location = await start(c)
    monkeypatch.setattr(settings, 'entra_client_id', '00000000-0000-0000-0000-000000000003')
    res = await c.get('/api/auth/entra/callback?' + ms.issue_code(location, ANNA))
    assert error_of(res.headers['Location']) == 'ENTRA_STATE_INVALID'


@pytest.mark.parametrize('value,expected', [
    ('/search?q=a', '/search?q=a'), ('//evil.example.org/x', '/'), ('https://evil.example.org', '/'),
    ('/\\evil.example.org', '/'), ('/x\ny', '/'), ('', '/'), ('evil', '/'), ('/' + 'a' * 600, '/'),
])
async def test_next_is_a_local_path(value, expected):
    assert entra.safe_next(value) == expected


async def test_no_open_redirect(app, ms, db):
    c = app.test_client()
    assert await sign_in(c, ms, ANNA, '//evil.example.org/x') == '/'


# --- Microsoft errors and id_token checks ----------------------------------------------------------

async def test_microsoft_error_is_not_echoed(app, ms, db):
    c = app.test_client()
    location = await start(c)
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))['state']
    res = await c.get('/api/auth/entra/callback?' + urllib.parse.urlencode(
        {'error': 'access_denied', 'error_description': '<script>alert(1)</script>', 'state': state}))
    assert error_of(res.headers['Location']) == 'ENTRA_DENIED' and 'script' not in res.headers['Location']
    location = await start(c)
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))['state']
    res = await c.get(f'/api/auth/entra/callback?error=server_error&state={state}')
    assert error_of(res.headers['Location']) == 'ENTRA_ERROR'


def _tampered(claims):
    good = sign(claims)
    head, _, sig = good.split('.')
    claims = dict(claims, oid=ANNA)
    return head + '.' + b64(json.dumps(claims).encode()) + '.' + sig


@pytest.mark.parametrize('case,kw,code', [
    ('wrong audience', {'aud': '00000000-0000-0000-0000-000000000003'}, 'ENTRA_TOKEN_INVALID'),
    ('wrong issuer', {'iss': 'https://login.microsoftonline.com/common/v2.0'}, 'ENTRA_TOKEN_INVALID'),
    ('other tenant', {'tid': OTHER_TENANT, 'iss': f'https://login.microsoftonline.com/{OTHER_TENANT}/v2.0'},
     'ENTRA_WRONG_TENANT'),
    ('wrong nonce', {'nonce': 'other'}, 'ENTRA_TOKEN_INVALID'),
    ('no nonce', {'nonce': None}, 'ENTRA_TOKEN_INVALID'),
    ('expired', {'exp': int(time.time()) - 600}, 'ENTRA_TOKEN_INVALID'),
    ('not yet valid', {'nbf': int(time.time()) + 600}, 'ENTRA_TOKEN_INVALID'),
    ('issued in the future', {'iat': int(time.time()) + 600}, 'ENTRA_TOKEN_INVALID'),
    ('no oid', {'oid': None}, 'ENTRA_TOKEN_INVALID'),
    ('v1 token', {'ver': '1.0'}, 'ENTRA_TOKEN_INVALID'),
])
async def test_id_token_claims(app, ms, db, case, kw, code):
    c = app.test_client()
    assert error_of(await sign_in(c, ms, BOB if case == 'no oid' else ANNA, **kw)) == code, case
    assert not (await session_of(c))['authenticated']


@pytest.mark.parametrize('case,token', [
    ('alg none', lambda cl: sign(cl, alg='none')),
    ('HS256 with the public key', lambda cl: sign(cl, alg='HS256')),
    ('unknown kid', lambda cl: sign(cl, key=KEY2, kid='k2')),
    ('right kid, wrong key', lambda cl: sign(cl, key=KEY2)),
    ('tampered payload', lambda cl: _tampered(dict(cl, oid=BOB))),
    ('no kid', lambda cl: sign(cl, kid='')),
    ('crit header', lambda cl: sign(cl, header_extra={'crit': ['exp']})),
    ('garbage', lambda cl: 'not.a.jwt'),
    ('two parts', lambda cl: 'abc.def'),
])
async def test_id_token_signature(app, ms, db, case, token):
    c = app.test_client()
    assert error_of(await sign_in(c, ms, BOB, token=token)) == 'ENTRA_TOKEN_INVALID', case
    assert not (await session_of(c))['authenticated']


async def test_rotated_key_is_fetched_again(app, ms, db):
    c = app.test_client()
    assert await sign_in(c, ms, ANNA) == '/'                  # keys cached
    ms.keys.append(jwk(KEY2, 'k2'))
    token = lambda cl: sign(cl, key=KEY2, kid='k2')         # noqa: E731
    # fetched a moment ago: an unknown kid is refused without asking again
    assert error_of(await sign_in(app.test_client(), ms, ANNA, token=token)) == 'ENTRA_TOKEN_INVALID'
    entra._jwks[TENANT]['at'] -= entra.JWKS_REFETCH + 1
    assert await sign_in(app.test_client(), ms, ANNA, token=token) == '/'


async def test_wrong_client_secret(app, ms, db, monkeypatch):
    c = app.test_client()
    location = await start(c)
    monkeypatch.setattr(settings, 'entra_client_secret', 'wrong-secret')
    res = await c.get('/api/auth/entra/callback?' + ms.issue_code(location, ANNA))
    assert error_of(res.headers['Location']) == 'ENTRA_ERROR'


async def test_graph_down_at_sign_in(app, ms, db):
    ms.down = True
    c = app.test_client()
    assert error_of(await sign_in(c, ms, ANNA)) == 'ENTRA_UNREACHABLE'


async def test_incomplete_config_fails_closed(app, ms, db, monkeypatch):
    monkeypatch.setattr(settings, 'entra_admin_group', '')
    c = app.test_client()
    res = await c.get('/api/auth/entra/start')
    assert error_of(res.headers['Location']) == 'ENTRA_CONFIG_ERROR'
    monkeypatch.setattr(settings, 'entra_admin_group', ADMINS)
    monkeypatch.setattr(settings, 'entra_tenant_id', 'example.com')
    res = await c.get('/api/auth/entra/start')
    assert error_of(res.headers['Location']) == 'ENTRA_CONFIG_ERROR'
    # never a fallback to local accounts
    s = await session_of(c)
    assert s['auth_mode'] == 'entra' and not s['needs_setup']
    res = await post(c, '/api/setup', {'login': 'admin', 'password': 'password123'})
    assert res.status_code == 400 and (await res.get_json())['error_code'] == 'LOCAL_AUTH_ONLY'


async def test_endpoints_only_in_entra_mode(app, db):
    c = app.test_client()
    assert (await c.get('/api/auth/entra/start')).status_code == 404
    assert (await c.get('/api/auth/entra/callback?code=x&state=y')).status_code == 404


async def test_password_login_refused_in_entra_mode(app, ms, db, monkeypatch):
    await auth.create_user('admin', 'password123')
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://dc1.example.com')
    c = app.test_client()
    res = await login(c)
    assert res.status_code == 400 and (await res.get_json())['error_code'] == 'PASSWORD_LOGIN_DISABLED'
    assert not (await session_of(c))['authenticated']


async def test_session_of_another_mode_ends(app, ms, db, monkeypatch):
    c = app.test_client()
    assert await sign_in(c, ms, ANNA) == '/'
    monkeypatch.setattr(settings, 'auth_mode', 'local')
    assert not (await session_of(c))['authenticated']


# --- re-check -------------------------------------------------------------------------------------

async def test_periodic_recheck(app, ms, db, monkeypatch):
    c = app.test_client()
    assert await sign_in(c, ms, ANNA) == '/'
    t0 = time.time()
    monkeypatch.setattr(settings, 'role_recheck_minutes', 15)
    # within 15 minutes: no Graph call
    n = len(ms.calls)
    monkeypatch.setattr(time, 'time', lambda: t0 + 14 * 60)
    assert (await session_of(c))['role'] == 'admin' and len(ms.calls) == n
    # demoted
    ms.users[ANNA]['groups'] = {OPERATORS}
    monkeypatch.setattr(time, 'time', lambda: t0 + 16 * 60)
    assert (await session_of(c))['role'] == 'operator'
    assert (await c.get('/api/admin/settings')).status_code == 403
    # renamed: the session shows the new UPN, the access row keeps the oid
    ms.users[ANNA]['upn'] = 'anna.new@example.com'
    monkeypatch.setattr(time, 'time', lambda: t0 + 32 * 60)
    s = await session_of(c)
    assert s['login'] == 'anna.new@example.com'
    assert (await access.get_row('entra', ANNA))['login'] == 'anna.new@example.com'
    # Graph down: the known role stays, the next try a minute later
    ms.down = True
    monkeypatch.setattr(time, 'time', lambda: t0 + 48 * 60)
    assert (await session_of(c))['role'] == 'operator'
    # disabled: the session ends
    ms.down = False
    ms.users[ANNA]['enabled'] = False
    monkeypatch.setattr(time, 'time', lambda: t0 + 50 * 60)
    assert not (await session_of(c))['authenticated']


async def test_recheck_deleted_user(app, ms, db, monkeypatch):
    c = app.test_client()
    assert await sign_in(c, ms, OTTO) == '/'
    del ms.users[OTTO]
    t0 = time.time()
    monkeypatch.setattr(time, 'time', lambda: t0 + 16 * 60)
    assert not (await session_of(c))['authenticated']


async def test_group_settings_change_rechecks_at_once(app, ms, db, monkeypatch):
    c = app.test_client()
    assert await sign_in(c, ms, NINA) == '/'
    monkeypatch.setattr(settings, 'entra_operator_group', OPERATORS)       # same group, by id now
    assert (await session_of(c))['role'] == 'operator'
    monkeypatch.setattr(settings, 'entra_operator_group', DECOY)
    assert not (await session_of(c))['authenticated']
    # Graph down right after a settings change: no known role -> the session ends
    c = app.test_client()
    assert await sign_in(c, ms, ANNA) == '/'
    ms.down = True
    monkeypatch.setattr(settings, 'entra_default_role', 'operator')
    assert not (await session_of(c))['authenticated']


# --- API tokens -------------------------------------------------------------------------------------

async def test_api_token_of_an_entra_user(app, ms, db, monkeypatch):
    monkeypatch.setattr(settings, 'api_enabled', True)
    c = app.test_client()
    assert await sign_in(c, ms, ANNA) == '/'
    res = await post(c, '/api/tokens', {'name': 'cli', 'scopes': ['api'], 'expires_days': 1})
    assert res.status_code == 201
    value = (await res.get_json())['token']
    row = (await tokens.list_tokens('entra', ANNA))[0]
    assert row['login'] == 'anna@example.com'
    assert len((await (await c.get('/api/tokens')).get_json())['tokens']) == 1
    bearer = {'Authorization': f'Bearer {value}'}
    other = app.test_client()
    me = await (await other.get('/api/v1/me', headers=bearer)).get_json()
    assert me['role'] == 'admin' and me['auth_mode'] == 'entra' and me['login'] == 'anna@example.com'
    # cached for ROLE_RECHECK_MINUTES
    ms.users[ANNA]['groups'] = set()
    assert (await other.get('/api/v1/me', headers=bearer)).status_code == 200
    # re-checked: no role any more
    tokens.clear_role_cache()
    assert (await other.get('/api/v1/me', headers=bearer)).status_code == 401
    # Graph down and no known role: 503
    ms.down = True
    tokens.clear_role_cache()
    res = await other.get('/api/v1/me', headers=bearer)
    assert res.status_code == 503 and (await res.get_json())['error_code'] == 'ENTRA_UNREACHABLE'


async def test_api_token_keeps_known_role_when_graph_is_down(app, ms, db, monkeypatch):
    monkeypatch.setattr(settings, 'api_enabled', True)
    value, _ = await tokens.create('entra', OTTO, {'name': 't', 'scopes': ['api'], 'expires_days': 1}, UNRESTRICTED,
                                   'test', display='otto@example.com')
    c = app.test_client()
    bearer = {'Authorization': f'Bearer {value}'}
    assert (await (await c.get('/api/v1/me', headers=bearer)).get_json())['role'] == 'operator'
    ms.down = True
    owner = f'entra:{OTTO}'
    role, _, fp = tokens._directory_roles[owner]
    tokens._directory_roles[owner] = (role, -10 ** 9, fp)
    assert (await c.get('/api/v1/me', headers=bearer)).status_code == 200


# --- administration -----------------------------------------------------------------------------------

async def test_admin_access_by_upn(app, ms, db):
    c = app.test_client()
    assert await sign_in(c, ms, ANNA) == '/'
    res = await c.put('/api/admin/access/otto@example.com', json={'servers': ['mx08']}, headers=CSRF)
    assert res.status_code == 200
    body = await res.get_json()
    assert body['key'] == OTTO and body['login'] == 'otto@example.com'
    row = await access.get_row('entra', OTTO)
    assert row['servers'] == ['mx08'] and row['login'] == 'otto@example.com'
    res = await c.put('/api/admin/access/nobody@example.com', json={'servers': ['mx08']}, headers=CSRF)
    assert res.status_code == 404
    users = {u['login']: u for u in (await (await c.get('/api/admin/access')).get_json())['users']}
    assert users['otto@example.com']['key'] == OTTO and users['anna@example.com']['key'] == ANNA
    assert users['anna@example.com']['role'] == 'admin'
    # the operator signs in: the server list applies
    o = app.test_client()
    assert await sign_in(o, ms, OTTO) == '/'
    assert (await session_of(o))['servers'] == ['mx08']
    # by oid (what the UI sends for a listed user): the UPN shown stays
    res = await c.put(f'/api/admin/access/{OTTO}', json={'servers': None}, headers=CSRF)
    assert res.status_code == 200
    assert (await access.get_row('entra', OTTO))['login'] == 'otto@example.com'
    users = {u['key']: u for u in (await (await c.get('/api/admin/access')).get_json())['users']}
    assert users[OTTO]['login'] == 'otto@example.com' and users[OTTO]['servers'] is None
    # an oid nobody has used yet: listed by its oid until the first sign-in
    new = '00000000-0000-0000-0000-000000000150'
    assert (await c.put(f'/api/admin/access/{new}', json={'servers': []}, headers=CSRF)).status_code == 200
    users = {u['key']: u for u in (await (await c.get('/api/admin/access')).get_json())['users']}
    assert users[new]['login'] == new
    res = await c.delete(f'/api/admin/access/{OTTO}', headers={**CSRF, 'Content-Type': 'application/json'})
    assert res.status_code == 204, await res.get_data(as_text=True)
    ms.down = True
    res = await c.put('/api/admin/access/new.user@example.com', json={'servers': []}, headers=CSRF)
    assert res.status_code == 503 and (await res.get_json())['error_code'] == 'ENTRA_UNREACHABLE'


async def test_settings_validation(app, ms, db, monkeypatch):
    for k in ('auth_mode', 'entra_tenant_id', 'entra_client_id', 'entra_client_secret', 'entra_admin_group'):
        monkeypatch.setattr(settings, k, '' if k != 'auth_mode' else 'auto')
    with pytest.raises(config_store.SettingsError) as e:
        await config_store.save({'AUTH_MODE': 'entra'}, [], 'test')
    assert set(e.value.errors) >= {'AUTH_MODE', 'ENTRA_TENANT_ID', 'ENTRA_CLIENT_ID', 'ENTRA_CLIENT_SECRET',
                                   'ENTRA_ADMIN_GROUP'}
    with pytest.raises(config_store.SettingsError) as e:
        await config_store.save({'ENTRA_TENANT_ID': 'example.com'}, [], 'test')
    assert 'GUID' in e.value.errors['ENTRA_TENANT_ID']
    with pytest.raises(config_store.SettingsError) as e:
        await config_store.save({'AUTH_MODE': 'ldap'}, [], 'test')
    assert 'LDAP_CONNECT' in e.value.errors['AUTH_MODE']
    full = {'AUTH_MODE': 'entra', 'ENTRA_TENANT_ID': TENANT, 'ENTRA_CLIENT_ID': CLIENT, 'ENTRA_CLIENT_SECRET': SECRET,
            'ENTRA_ADMIN_GROUP': 'MLP Admins'}
    await config_store.save(full, [], 'test')
    assert auth.auth_mode() == 'entra' and settings.entra_admin_group == 'MLP Admins'
    # unsetting a required value while in entra mode
    with pytest.raises(config_store.SettingsError) as e:
        await config_store.save({}, ['ENTRA_ADMIN_GROUP'], 'test')
    assert 'ENTRA_ADMIN_GROUP' in e.value.errors
    with pytest.raises(config_store.SettingsError):
        await config_store.save({'ENTRA_CLIENT_SECRET': ''}, [], 'test')
    # another tenant needs the secret again
    with pytest.raises(config_store.SettingsError) as e:
        await config_store.save({'ENTRA_TENANT_ID': OTHER_TENANT}, [], 'test')
    assert 'ENTRA_CLIENT_SECRET' in e.value.errors['ENTRA_TENANT_ID']
    # the rescue always works
    await config_store.save({'AUTH_MODE': 'auto'}, [], 'test')
    assert auth.auth_mode() == 'local'
    await config_store.save({'AUTH_MODE': 'entra'}, [], 'test')
    await config_store.save({}, ['AUTH_MODE'], 'test')
    assert auth.auth_mode() == 'local'


async def test_entratest_prints_no_secrets(ms, db):
    lines = []
    assert entra.diagnose('nina@example.com', lines.append)
    text = '\n'.join(lines)
    assert SECRET not in text and 'app-token' not in text
    assert 'ENTRA_CLIENT_SECRET): set' in text
    assert f'group {ADMINS!r} = {ADMINS} (MLP Admins)' in text
    assert "group 'MLP Operators' = " + OPERATORS in text
    assert 'role: operator' in text and 'account enabled' in text
    # missing permissions: a hint
    ms.graph_status = 403
    lines = []
    assert not entra.diagnose('nina@example.com', lines.append)
    assert 'User.Read.All' in '\n'.join(lines)
    # a wrong secret: the reason without trace ids
    ms.graph_status = None
    settings.entra_client_secret = 'wrong'
    lines = []
    assert not entra.diagnose('', lines.append)
    text = '\n'.join(lines)
    assert 'invalid_client' in text and 'Trace ID' not in text and 'wrong' not in text.replace('wrong-', '')


async def test_ambiguous_group_name_is_ignored(ms, db, monkeypatch):
    ms.groups[DECOY] = 'MLP Operators'
    res = await entra.lookup(OTTO)
    assert res.found and res.role is None     # the operator group could not be resolved: no role from it
    lines = []
    entra.diagnose('', lines.append)
    assert any('matches 2 groups' in ln for ln in lines)


async def test_admin_entra_check_endpoint(app, ms, db):
    c = app.test_client()
    assert await sign_in(c, ms, ANNA) == '/'
    res = await post(c, '/api/admin/entra-test', {'upn': 'otto@example.com'})
    body = await res.get_json()
    assert res.status_code == 200 and body['ok'] and SECRET not in json.dumps(body)
    res = await post(c, '/api/admin/entra-test', {'upn': 'bad name<>'})
    assert res.status_code == 400
