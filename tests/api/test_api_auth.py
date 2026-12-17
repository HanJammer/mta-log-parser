"""Session, setup, login/logout, throttling, CSRF, accounts and other security behaviour."""
import re
import sys
import time
import types

import pytest

from api.api_helpers import CSRF, login, post
from mlp import auth, security, settings

pytestmark = pytest.mark.asyncio


async def _json(res):
    return await res.get_json()


# --- session / setup ---------------------------------------------------------------------------

async def test_session_anonymous_needs_setup(client, db):
    res = await client.get('/api/session')
    assert res.status_code == 200
    data = await _json(res)
    assert data['authenticated'] is False and data['login'] is None
    assert data['auth_mode'] == 'local' and data['needs_setup'] is True
    assert 'version' in data
    assert set(data['config']) == {'mail_domain'}


async def test_setup_flow(client, db):
    res = await post(client, '/api/setup', {'login': 'first.admin', 'password': 'longenough1'})
    assert res.status_code == 201
    assert (await _json(res)) == {'login': 'first.admin'}
    data = await _json(await client.get('/api/session'))
    assert data['authenticated'] is True and data['login'] == 'first.admin' and data['needs_setup'] is False
    for key in ('mta', 'mail_domain', 'default_limit', 'max_limit', 'housekeeping_days', 'datetime_format',
                'gui_max_log_period', 'exclude_from_top_senders', 'exclude_from_top_recipients', 'exclude_columns'):
        assert key in data['config']
    assert data['config']['exclude_columns'] == []
    # second setup refused, even from an anonymous client
    other = client.app.test_client()
    res = await post(other, '/api/setup', {'login': 'intruder', 'password': 'longenough1'})
    assert res.status_code == 409
    assert await auth.get_user('intruder') is None


@pytest.mark.parametrize('body', [
    {'login': 'ab', 'password': 'longenough1'},
    {'login': '<script>x</script>', 'password': 'longenough1'},
    {'login': 'good.name', 'password': 'short'},
    {'login': 'good.name'},
    {'password': 'longenough1'},
])
async def test_setup_validation(client, db, body):
    res = await post(client, '/api/setup', body)
    assert res.status_code == 400
    assert (await _json(res))['error'] is True
    assert await auth.count_users() == 0


async def test_password_is_hashed(client, db):
    await post(client, '/api/setup', {'login': 'admin', 'password': 'password123'})
    row = await auth.get_user('admin')
    assert 'password' not in row
    assert row['password_hash'] != 'password123' and row['password_hash'].startswith(('scrypt:', 'pbkdf2:'))


# --- 401 / 404 / CSRF ------------------------------------------------------------------------

@pytest.mark.parametrize('path', ['/api/emails', '/api/emails/AAA111', '/api/users', '/api/facets',
                                  '/api/stats?statuses=sent', '/api/stats?top_senders=1'])
async def test_unauthenticated_get_is_401_json(client, db, path):
    res = await client.get(path)
    assert res.status_code == 401
    assert 'Location' not in res.headers
    assert (await _json(res)) == {'error': True, 'error_code': 'UNAUTHORIZED', 'message': 'Authentication required.'}


@pytest.mark.parametrize('method,path,body', [
    ('POST', '/api/users', {'login': 'eve.hacker', 'password': 'password123'}),
    ('PUT', '/api/users/admin', {'password': 'password999'}),
    ('DELETE', '/api/users/admin', None),
])
async def test_unauthenticated_account_management_is_401(client, user, method, path, body):
    res = await post(client, path, body, method=method)
    assert res.status_code == 401
    assert await auth.get_user('eve.hacker') is None
    assert await auth.authenticate_local('admin', 'password123') is not None


async def test_unknown_api_path_is_json_404(client, db):
    res = await client.get('/api/nope')
    assert res.status_code == 404
    assert (await _json(res))['error_code'] == 'NOT_FOUND'


async def test_process_check_is_public(client, db):
    res = await client.get('/api/process_check')
    assert res.status_code == 200
    assert 'processing' in await _json(res)


@pytest.mark.parametrize('kwargs', [
    {'json': {'login': 'admin', 'password': 'password123'}},                            # no X-Requested-With
    {'json': {'login': 'admin', 'password': 'password123'}, 'headers': {'X-Requested-With': 'XMLHttpRequest'}},
    {'form': {'login': 'admin', 'password': 'password123'}, 'headers': CSRF},          # form post
    {'data': '{"login": "admin", "password": "password123"}', 'headers': {**CSRF, 'Content-Type': 'text/plain'}},
])
async def test_csrf_guard_rejects(client, user, kwargs):
    res = await client.post('/api/login', **kwargs)
    assert res.status_code == 403
    assert (await _json(res))['error_code'] == 'CSRF_FAILED'
    assert (await _json(await client.get('/api/session')))['authenticated'] is False


async def test_csrf_guard_on_logout_and_users(authed):
    assert (await authed.post('/api/logout')).status_code == 403
    assert (await authed.delete('/api/users/admin')).status_code == 403
    assert (await authed.get('/api/logout')).status_code in (404, 405)   # logout is POST only
    assert (await _json(await authed.get('/api/session')))['authenticated'] is True


# --- login / logout --------------------------------------------------------------------------

async def test_login_logout(client, user):
    res = await login(client, 'admin', 'wrong-password')
    assert res.status_code == 401
    assert (await _json(res))['error_code'] == 'INVALID_CREDENTIALS'
    res = await login(client, 'nobody', 'password123')
    assert res.status_code == 401
    res = await login(client)
    assert res.status_code == 200 and (await _json(res)) == {'login': 'admin', 'role': 'admin'}
    cookie = res.headers.get('Set-Cookie', '')
    assert 'mlp_session=' in cookie and 'HttpOnly' in cookie and 'SameSite=Lax' in cookie
    assert (await client.get('/api/emails')).status_code == 200
    res = await post(client, '/api/logout')
    assert res.status_code == 204
    assert (await client.get('/api/emails')).status_code == 401


@pytest.mark.parametrize('body', [{'login': 'admin'}, {'login': 'admin', 'password': ''}, {'login': 1, 'password': 2}, []])
async def test_login_rejects_missing_or_empty_fields(client, user, body):
    res = await post(client, '/api/login', body)
    assert res.status_code == 400


async def test_login_throttling(client, user):
    for _ in range(settings.login_max_failures):
        assert (await login(client, 'admin', 'bad-password')).status_code == 401
    res = await login(client)              # correct password, but throttled
    assert res.status_code == 429
    assert int(res.headers['Retry-After']) > 0
    # another login from the same IP is not blocked by the per-(IP, login) limit
    assert (await login(client, 'someone', 'bad-password')).status_code == 401


async def test_login_throttling_behind_a_trusted_proxy(client, user, monkeypatch):
    """Behind a reverse proxy every login comes from the proxy: with TRUSTED_PROXIES the limit is per real client."""
    monkeypatch.setattr(settings, 'trusted_proxies', ['172.20.0.0/16'])

    async def attempt(password, forwarded_for, proxy='172.20.0.5'):
        return await client.open('/api/login', method='POST', json={'login': 'admin', 'password': password},
                                 headers={**CSRF, 'X-Forwarded-For': forwarded_for},
                                 scope_base={'client': (proxy, 40000)})

    for _ in range(settings.login_max_failures):
        assert (await attempt('bad-password', '198.51.100.7')).status_code == 401
    assert (await attempt('password123', '198.51.100.7')).status_code == 429      # that client is throttled
    assert (await attempt('password123', '198.51.100.8')).status_code == 200      # a colleague behind the same proxy
    # a connection that is not from the proxy cannot pick an address with the header
    for _ in range(settings.login_max_failures):
        assert (await attempt('bad-password', '198.51.100.9', proxy='203.0.113.50')).status_code == 401
    assert (await attempt('password123', '198.51.100.10', proxy='203.0.113.50')).status_code == 429


def test_throttle_window_expires():
    t = security.LoginThrottle(max_failures=2, max_failures_ip=100, window=1)
    t.failure('1.2.3.4', 'x')
    t.failure('1.2.3.4', 'X')            # login is case-insensitive for throttling
    assert t.retry_after('1.2.3.4', 'x') > 0
    assert t.retry_after('5.6.7.8', 'x') == 0
    time.sleep(1.05)
    assert t.retry_after('1.2.3.4', 'x') == 0
    t.failure('1.2.3.4', 'x')
    t.success('1.2.3.4', 'x')
    assert t.retry_after('1.2.3.4', 'x') == 0


async def test_session_expiry(authed):
    async with authed.session_transaction() as sess:
        sess['iat'] = int(time.time()) - settings.session_lifetime_hours * 3600 - 10
    assert (await authed.get('/api/emails')).status_code == 401


async def test_forged_session_without_iat_rejected(authed):
    async with authed.session_transaction() as sess:
        del sess['iat']
    assert (await authed.get('/api/emails')).status_code == 401


# --- legacy plaintext upgrade ------------------------------------------------------------------

async def test_legacy_plaintext_password_upgrade(client, db):
    d, conn = db
    await d.table('auth').insert({'id': 'oldadmin', 'password': 'legacy-pass'}).run(conn)
    assert (await login(client, 'oldadmin', 'wrong')).status_code == 401
    row = await auth.get_user('oldadmin')
    assert row == {'id': 'oldadmin', 'password': 'legacy-pass'}           # untouched on failure
    assert (await login(client, 'oldadmin', 'legacy-pass')).status_code == 200
    row = await auth.get_user('oldadmin')
    assert 'password' not in row and row['password_hash'].startswith(('scrypt:', 'pbkdf2:'))
    # the upgraded hash works and the session survives the upgrade
    assert (await client.get('/api/emails')).status_code == 200
    other = client.app.test_client()
    assert (await login(other, 'oldadmin', 'legacy-pass')).status_code == 200


# --- account management ----------------------------------------------------------------------

async def test_users_crud(authed):
    res = await authed.get('/api/users')
    assert res.status_code == 200 and (await _json(res)) == [{'login': 'admin', 'role': 'admin'}]

    res = await post(authed, '/api/users', {'login': 'second.user', 'password': 'password456'})
    assert res.status_code == 201 and (await _json(res)) == {'login': 'second.user', 'role': 'operator'}
    assert (await post(authed, '/api/users', {'login': 'second.user', 'password': 'password456'})).status_code == 409
    assert (await post(authed, '/api/users', {'login': 'x', 'password': 'password456'})).status_code == 400
    assert (await post(authed, '/api/users', {'login': 'valid.name', 'password': '1234567'})).status_code == 400

    body = await _json(await authed.get('/api/users'))
    assert body == [{'login': 'admin', 'role': 'admin'}, {'login': 'second.user', 'role': 'operator'}]
    assert 'password' not in str(body)

    res = await post(authed, '/api/users/second.user', {'password': 'changed-pass'}, method='PUT')
    assert res.status_code == 200
    other = authed.app.test_client()
    assert (await login(other, 'second.user', 'password456')).status_code == 401
    assert (await login(other, 'second.user', 'changed-pass')).status_code == 200
    assert (await post(authed, '/api/users/ghost', {'password': 'changed-pass'}, method='PUT')).status_code == 404
    assert (await post(authed, '/api/users/second.user', {'password': 'short'}, method='PUT')).status_code == 400

    res = await post(authed, '/api/users/second.user', method='DELETE')
    assert res.status_code == 204
    assert (await _json(await authed.get('/api/users'))) == [{'login': 'admin', 'role': 'admin'}]
    assert (await post(authed, '/api/users/ghost', method='DELETE')).status_code == 404


async def test_cannot_delete_last_account(authed):
    res = await post(authed, '/api/users/admin', method='DELETE')
    assert res.status_code == 409
    assert (await _json(res))['error_code'] == 'LAST_ACCOUNT'
    assert await auth.get_user('admin') is not None


async def test_deleted_user_session_is_invalidated(authed):
    await auth.create_user('victim', 'password789')
    victim = authed.app.test_client()
    assert (await login(victim, 'victim', 'password789')).status_code == 200
    assert (await victim.get('/api/emails')).status_code == 200
    assert (await post(authed, '/api/users/victim', method='DELETE')).status_code == 204
    assert (await victim.get('/api/emails')).status_code == 401
    # re-creating the account does not revive the old session
    await auth.create_user('victim', 'password789')
    assert (await victim.get('/api/emails')).status_code == 401


async def test_password_change_invalidates_other_sessions(authed):
    other = authed.app.test_client()
    assert (await login(other)).status_code == 200
    res = await post(authed, '/api/users/admin', {'password': 'brand-new-pass'}, method='PUT')
    assert res.status_code == 200
    assert (await authed.get('/api/emails')).status_code == 200      # own session kept
    assert (await other.get('/api/emails')).status_code == 401


async def test_delete_self(authed):
    await auth.create_user('keeper', 'password789')
    assert (await post(authed, '/api/users/admin', method='DELETE')).status_code == 204
    assert (await authed.get('/api/emails')).status_code == 401


# --- secret key ------------------------------------------------------------------------------

def test_secret_key_generated_and_persisted(tmp_path, caplog):
    inst = str(tmp_path / 'instance')
    for default in ('', 'SetThis!InYourEnv', 'ChangeMe'):
        k1 = security.resolve_secret_key(default, inst)
        k2 = security.resolve_secret_key(default, inst)
        assert k1 == k2 and len(k1) >= 32 and k1 not in settings.insecure_secret_keys
    assert (tmp_path / 'instance' / 'secret_key').read_text().strip() == k1
    assert 'SECRET_KEY' in caplog.text
    strong = 'a-very-long-and-random-secret-key-value'
    assert security.resolve_secret_key(strong, inst) == strong


# --- LDAP (python-ldap faked) ----------------------------------------------------------------
# The fake mirrors what python-ldap 3.4 does against a real slapd (checked in the app image): errors carry a
# dict in args[0] with result/desc/info; a search base under a referral object raises REFERRAL with
# info "Referral:\n<url>"; an unreachable server raises SERVER_DOWN; search results may contain
# continuation references as (None, [urls]).

class _FakeLdapModule(types.ModuleType):
    """Minimal stand-in for python-ldap recording binds and searches per server URL."""

    def __init__(self, users):
        super().__init__('ldap')
        self.users = users           # {sAMAccountName: (password, userPrincipalName)}
        self.calls = []
        self.down = set()            # server URLs that cannot be reached
        self.referrals = {}          # {search base: referral URL}
        self.SCOPE_SUBTREE = 2
        self.OPT_REFERRALS = 8
        self.OPT_NETWORK_TIMEOUT = 20485
        self.OPT_TIMEOUT = 20482

        class LDAPError(Exception):
            pass

        def sub(name):
            return type(name, (LDAPError,), {})

        self.LDAPError = LDAPError
        for name in ('INVALID_CREDENTIALS', 'SERVER_DOWN', 'TIMEOUT', 'CONNECT_ERROR', 'REFERRAL', 'NO_SUCH_OBJECT',
                     'INVALID_DN_SYNTAX', 'FILTER_ERROR'):
            setattr(self, name, sub(name))
        flt = types.ModuleType('ldap.filter')

        def escape_filter_chars(s):
            out = s.replace('\\', r'\5c').replace('*', r'\2a').replace('(', r'\28').replace(')', r'\29')
            return out.replace('\x00', r'\00')
        flt.escape_filter_chars = escape_filter_chars
        self.filter = flt
        mod = self

        def find(who):
            for name, (pw, upn) in mod.users.items():
                if who in (name, upn, f'CN={name},DC=example', f'{name}@example.com'):
                    return name, pw, upn
            return None

        class Conn:
            protocol_version = 3

            def __init__(self, url):
                self.url = url

            def set_option(self, *a):
                pass

            def _check_up(self):
                if self.url in mod.down:
                    raise mod.SERVER_DOWN({'result': -1, 'desc': "Can't contact LDAP server", 'errno': 110,
                                           'ctrls': [], 'info': 'Operation timed out'})

            def simple_bind_s(self, who, cred):
                mod.calls.append(('bind', self.url, who, cred))
                self._check_up()
                if who == settings.ldap_bind_dn and cred == 'svc-pass':
                    return
                u = find(who)
                if who == settings.ldap_bind_dn or not cred or not u or u[1] != cred:
                    raise mod.INVALID_CREDENTIALS({'msgtype': 97, 'msgid': 1, 'result': 49, 'desc': 'Invalid credentials',
                                                   'ctrls': [], 'info': '80090308: LdapErr: DSID-0C090569, comment: '
                                                   'AcceptSecurityContext error, data 52e, v4563\x00'})

            def search_s(self, base, scope, criteria, attrs):
                mod.calls.append(('search', self.url, criteria))
                self._check_up()
                if base in mod.referrals:
                    raise mod.REFERRAL({'msgtype': 101, 'msgid': 2, 'result': 10, 'desc': 'Referral', 'ctrls': [],
                                        'info': 'Referral:\n' + mod.referrals[base]})
                wanted = set(re.findall(r'\([A-Za-z]+=([^()]*)\)', criteria))
                out = [(f'CN={n},DC=example', {'sAMAccountName': [n.encode()], 'userPrincipalName': [upn.encode()]})
                       for n, (pw, upn) in mod.users.items() if n in wanted or upn in wanted]
                return out + [(None, ['ldap://other.example.net/DC=other,DC=example,DC=net'])]

            def unbind_s(self):
                pass

        self.initialize = lambda uri: Conn(uri)


@pytest.fixture
def fake_ldap(monkeypatch):
    mod = _FakeLdapModule({'jdoe': ('ldap-secret', 'john.doe@corp.example.com')})
    monkeypatch.setitem(sys.modules, 'ldap', mod)
    monkeypatch.setitem(sys.modules, 'ldap.filter', mod.filter)
    monkeypatch.setattr(settings, 'ldap_connect', 'ldap://ldap.invalid')
    monkeypatch.setattr(settings, 'ldap_bind_dn', 'CN=svc,DC=example')
    monkeypatch.setattr(settings, 'ldap_bind_dn_pwd', 'svc-pass')
    monkeypatch.setattr(settings, 'ldap_searchbase', 'DC=example')
    monkeypatch.setattr(settings, 'ldap_username_attr', 'sAMAccountName')
    monkeypatch.setattr(settings, 'ldap_username_domain_part', 'example.com')
    return mod


def _binds(mod):
    return [c for c in mod.calls if c[0] == 'bind']


async def test_ldap_login(client, db, fake_ldap):
    data = await _json(await client.get('/api/session'))
    assert data['auth_mode'] == 'ldap' and data['needs_setup'] is False
    assert (await login(client, 'jdoe', 'wrong')).status_code == 401
    assert (await login(client, 'jdoe', 'ldap-secret')).status_code == 200
    assert (await client.get('/api/emails')).status_code == 200
    assert ('bind', 'ldap://ldap.invalid', 'jdoe@example.com', 'ldap-secret') in _binds(fake_ldap)
    res = await client.get('/api/users')
    assert res.status_code == 400 and (await _json(res))['error_code'] == 'LOCAL_AUTH_ONLY'
    assert (await post(client, '/api/setup', {'login': 'x.y.z', 'password': 'password123'})).status_code == 400


async def test_ldap_empty_password_never_binds(client, db, fake_ldap):
    assert await auth.authenticate_ldap('jdoe', '') is None
    assert fake_ldap.calls == []
    assert (await post(client, '/api/login', {'login': 'jdoe', 'password': ''})).status_code == 400


async def test_ldap_filter_is_escaped(db, fake_ldap):
    assert auth._ldap_authenticate_sync('*', 'x') is None
    searches = [c[2] for c in fake_ldap.calls if c[0] == 'search']
    assert searches == [r'(sAMAccountName=\2a)']
    # logins outside the allowed character set never reach LDAP
    fake_ldap.calls.clear()
    assert await auth.authenticate_ldap('j*)(uid=*', 'x') is None
    assert fake_ldap.calls == []


async def test_ldap_login_by_sam_or_upn(client, db, fake_ldap, monkeypatch):
    monkeypatch.setattr(settings, 'ldap_username_attr', 'sAMAccountName, userPrincipalName')
    assert auth.ldap_filter('a*b', fake_ldap.filter.escape_filter_chars) == \
        r'(|(sAMAccountName=a\2ab)(userPrincipalName=a\2ab))'
    monkeypatch.setattr(settings, 'ldap_searchfilter', '(&(objectClass=user)(%s=%s))')
    assert auth.ldap_filter('jdoe', fake_ldap.filter.escape_filter_chars) == \
        '(|(&(objectClass=user)(sAMAccountName=jdoe))(&(objectClass=user)(userPrincipalName=jdoe)))'
    # typed userPrincipalName: bound as that UPN (never "upn@domain"), session login = sAMAccountName
    res = await login(client, 'john.doe@corp.example.com', 'ldap-secret')
    assert res.status_code == 200 and (await _json(res))['login'] == 'jdoe'
    assert ('bind', 'ldap://ldap.invalid', 'john.doe@corp.example.com', 'ldap-secret') in _binds(fake_ldap)
    assert not any('@example.com@' in str(c) for c in _binds(fake_ldap))
    assert (await _json(await client.get('/api/session')))['login'] == 'jdoe'
    # and by sAMAccountName as before
    assert auth._ldap_authenticate_sync('jdoe', 'ldap-secret') == ('jdoe', 'admin')
    assert auth._ldap_authenticate_sync('john.doe@corp.example.com', 'nope') is None


async def test_ldap_failover_to_next_server(db, fake_ldap, monkeypatch, caplog):
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://dc1.example.com:636, ldaps://dc2.example.com:636')
    fake_ldap.down.add('ldaps://dc1.example.com:636')
    assert auth._ldap_authenticate_sync('jdoe', 'ldap-secret') == ('jdoe', 'admin')
    # the user is bound on the server that answered the search
    assert _binds(fake_ldap)[-1][1] == 'ldaps://dc2.example.com:636'
    assert 'dc1.example.com' in caplog.text and 'trying the next server' in caplog.text
    # a wrong password is final: no other server is asked
    fake_ldap.down.clear()
    fake_ldap.calls.clear()
    assert auth._ldap_authenticate_sync('jdoe', 'bad') is None
    assert {c[1] for c in fake_ldap.calls} == {'ldaps://dc1.example.com:636'}


async def test_ldap_all_servers_down(client, db, fake_ldap, monkeypatch, caplog):
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://dc1.example.com ldaps://dc2.example.com')
    fake_ldap.down.update({'ldaps://dc1.example.com', 'ldaps://dc2.example.com'})
    res = await login(client, 'jdoe', 'ldap-secret')
    body = await _json(res)
    assert res.status_code == 503 and body['error_code'] == 'LDAP_UNREACHABLE'
    assert 'dc1' not in str(body)
    assert 'none of the LDAP_CONNECT servers could be reached' in caplog.text


async def test_ldap_referral_is_explained_in_the_log_only(client, db, fake_ldap, monkeypatch, caplog):
    monkeypatch.setattr(settings, 'ldap_searchbase', 'OU=Staff,DC=other,DC=example,DC=net')
    fake_ldap.referrals['OU=Staff,DC=other,DC=example,DC=net'] = 'ldap://other.example.net/OU=Staff,DC=other,DC=example,DC=net'
    res = await login(client, 'jdoe', 'ldap-secret')
    body = await _json(res)
    assert res.status_code == 502 and body['error_code'] == 'LDAP_ERROR'
    assert 'other.example.net' not in str(body) and 'Staff' not in str(body)
    assert 'LDAP search failed on ldap://ldap.invalid' in caplog.text
    assert 'refers to ldap://other.example.net/' in caplog.text and 'Global Catalog' in caplog.text
    # referrals are never followed
    assert {c[1] for c in fake_ldap.calls} == {'ldap://ldap.invalid'}


async def test_ldap_service_bind_error_names_the_ad_code(db, fake_ldap, monkeypatch, caplog):
    monkeypatch.setattr(settings, 'ldap_bind_dn_pwd', 'wrong')
    with pytest.raises(auth.AuthError) as ei:
        auth._ldap_authenticate_sync('jdoe', 'ldap-secret')
    assert ei.value.error_code == 'LDAP_BIND_ERROR'
    assert 'service bind failed' in caplog.text and 'data 52e' in caplog.text


async def test_ldap_bad_settings_are_explained(client, db, fake_ldap, monkeypatch, caplog):
    # an LDAP_CONNECT entry without a scheme is skipped with an explanation, the next one is used
    monkeypatch.setattr(settings, 'ldap_connect', 'dc1.example.com ldap://ldap.invalid')
    assert auth._ldap_authenticate_sync('jdoe', 'ldap-secret') == ('jdoe', 'admin')
    assert "'dc1.example.com' is not an LDAP URL" in caplog.text
    # a filter without two %s
    monkeypatch.setattr(settings, 'ldap_searchfilter', '(sAMAccountName=%s)')
    res = await login(client, 'jdoe', 'ldap-secret')
    assert res.status_code == 500 and (await _json(res))['error_code'] == 'LDAP_CONFIG_ERROR'
    assert 'invalid LDAP_SEARCHFILTER' in caplog.text
    out = []
    assert auth.ldap_diagnose('jdoe', '', out=out.append) is False
    assert 'must contain two %s' in '\n'.join(out)


async def test_ldap_diagnose(db, fake_ldap, monkeypatch):
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://dc1.example.com ldaps://dc2.example.com')
    fake_ldap.down.add('ldaps://dc1.example.com')
    out = []
    assert auth.ldap_diagnose('jdoe', 'ldap-secret', out=out.append) is True
    text = '\n'.join(out)
    assert 'svc-pass' not in text and 'ldap-secret' not in text
    assert "FAIL  service bind: Can't contact LDAP server" in text
    assert 'ok    search: 1 entry, 1 search reference(s) not followed' in text
    assert "ok    user bind as 'jdoe@example.com'; session login: 'jdoe'" in text
    out.clear()
    assert auth.ldap_diagnose('nobody', '', out=out.append) is False
    assert 'the login was not found' in '\n'.join(out)
    out.clear()
    assert auth.ldap_diagnose('j' * 65, '', out=out.append) is False
    assert 'the login page accepts only' in out[-1]


# --- error handling --------------------------------------------------------------------------

async def test_unhandled_error_has_no_traceback(make_app, db, monkeypatch):
    monkeypatch.setattr(settings, 'DEBUG', True)
    app = make_app('')

    @app.route('/boom')
    async def boom():
        raise RuntimeError('secret internals')

    res = await app.test_client().get('/boom')
    assert res.status_code == 500
    body = await res.get_data(as_text=True)
    assert 'secret internals' not in body and 'Traceback' not in body
    assert (await res.get_json())['error_code'] == 'UNKNOWN_ERROR'


async def test_exclude_gui_columns_in_session(authed, monkeypatch):
    monkeypatch.setattr(settings, 'exclude_gui_columns', ['relay', 'sasl'])
    data = await _json(await authed.get('/api/session'))
    assert data['config']['exclude_columns'] == ['relay', 'sasl']
