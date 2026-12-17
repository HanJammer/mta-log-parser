"""
LDAP groups -> roles (2.8) against a fake python-ldap that knows group entries. The real lookups (Active Directory
memberOf, LDAP_MATCHING_RULE_IN_CHAIN, OpenLDAP groupOfNames) are not verifiable here: check them with
``run.sh ldaptest <login>`` or the LDAP check of the administration panel.
"""
import re
import sys
import time
import types

import pytest

from api.api_helpers import login, post
from mlp import access, auth, settings

pytestmark = pytest.mark.asyncio

BASE = 'DC=example,DC=com'
ADMINS = f'CN=mlp_admins,OU=Groups,{BASE}'
OPERATORS = f'CN=mlp_operators,OU=Groups,{BASE}'
DECOY = f'CN=mlp_admins,OU=Other,{BASE}'      # same name, another OU
NESTED = f'CN=helpdesk,OU=Groups,{BASE}'      # member of mlp_operators


def _unescape(v: str) -> str:
    return re.sub(r'\\([0-9a-fA-F]{2})', lambda m: chr(int(m.group(1), 16)), v)


class FakeLdap(types.ModuleType):
    def __init__(self):
        super().__init__('ldap')
        self.SCOPE_SUBTREE, self.SCOPE_BASE = 2, 0
        self.OPT_REFERRALS, self.OPT_NETWORK_TIMEOUT, self.OPT_TIMEOUT = 8, 20485, 20482
        self.calls = []
        self.down = False

        class LDAPError(Exception):
            pass
        self.LDAPError = LDAPError
        for name in ('INVALID_CREDENTIALS', 'SERVER_DOWN', 'TIMEOUT', 'CONNECT_ERROR', 'REFERRAL', 'NO_SUCH_OBJECT',
                     'INVALID_DN_SYNTAX', 'FILTER_ERROR'):
            setattr(self, name, type(name, (LDAPError,), {}))
        flt = types.ModuleType('ldap.filter')
        flt.escape_filter_chars = lambda s: (s.replace('\\', r'\5c').replace('*', r'\2a').replace('(', r'\28')
                                             .replace(')', r'\29').replace('\x00', r'\00'))
        self.filter = flt
        # users: name -> (password, dn, memberOf)
        self.users = {
            'anna': ('pw-anna', f'CN=anna,OU=Staff,{BASE}', [ADMINS]),
            'otto': ('pw-otto', f'CN=otto,OU=Staff,{BASE}', [OPERATORS]),
            'nina': ('pw-nina', f'CN=nina,OU=Staff,{BASE}', [NESTED]),        # operator through nesting only
            'eve': ('pw-eve', f'CN=eve,OU=Staff,{BASE}', [DECOY]),            # in the decoy group only
            'bob': ('pw-bob', f'CN=bob,OU=Staff,{BASE}', []),
        }
        self.groups = {
            ADMINS: {'cn': 'mlp_admins', 'member': [f'CN=anna,OU=Staff,{BASE}']},
            OPERATORS: {'cn': 'mlp_operators', 'member': [f'CN=otto,OU=Staff,{BASE}', NESTED]},
            DECOY: {'cn': 'mlp_admins', 'member': [f'CN=eve,OU=Staff,{BASE}']},
            NESTED: {'cn': 'helpdesk', 'member': [f'CN=nina,OU=Staff,{BASE}']},
        }
        mod = self

        def in_chain(user_dn, group_dn, seen=()):
            members = mod.groups.get(group_dn, {}).get('member', [])
            if user_dn in members:
                return True
            return any(in_chain(user_dn, m, seen + (group_dn,)) for m in members if m in mod.groups and m not in seen)

        class Conn:
            protocol_version = 3

            def __init__(self, url):
                self.url = url

            def set_option(self, *a):
                pass

            def unbind_s(self):
                pass

            def simple_bind_s(self, who, cred):
                mod.calls.append(('bind', who))
                if mod.down:
                    raise mod.SERVER_DOWN({'desc': "Can't contact LDAP server"})
                if who == settings.ldap_bind_dn and cred == 'svc-pass':
                    return
                for name, (pw, dn, _) in mod.users.items():
                    if who in (dn, f'{name}@example.com') and cred == pw:
                        return
                raise mod.INVALID_CREDENTIALS({'desc': 'Invalid credentials'})

            def search_s(self, base, scope, criteria, attrs):
                mod.calls.append(('search', base, scope, criteria))
                if mod.down:
                    raise mod.SERVER_DOWN({'desc': "Can't contact LDAP server"})
                m = re.search(r'memberOf:1\.2\.840\.113556\.1\.4\.1941:=([^)]*)\)', criteria)
                if m:       # nested membership, base search on the user
                    return [(base, {})] if in_chain(base, _unescape(m.group(1))) else []
                if criteria.startswith('(&(|(objectClass=group)'):
                    cn = _unescape(re.search(r'\(cn=([^)]*)\)\)$', criteria).group(1)).lower()
                    return [(dn, {'cn': [g['cn'].encode()], **({'groupType': [str(g['type']).encode()]}
                                                                    if 'type' in g else {})})
                            for dn, g in mod.groups.items() if g['cn'].lower() == cn and dn.lower().endswith(base.lower())]
                if criteria == '(objectClass=*)' and base in mod.groups:     # read the group entry itself
                    g = mod.groups[base]
                    return [(base, {'groupType': [str(g['type']).encode()]} if 'type' in g else {})]
                if base in mod.groups:      # member search on the group
                    dns = [_unescape(x) for x in re.findall(r'\((?:member|uniqueMember)=([^)]*)\)', criteria)]
                    return [(base, {})] if any(d in mod.groups[base]['member'] for d in dns) else []
                wanted = {_unescape(v) for v in re.findall(r'\([A-Za-z]+=([^()]*)\)', criteria)}
                out = []
                for name, (pw, dn, member_of) in mod.users.items():
                    if name in wanted or f'{name}@example.com' in wanted:
                        a = {'sAMAccountName': [name.encode()], 'userPrincipalName': [f'{name}@example.com'.encode()]}
                        if 'memberOf' in attrs:
                            a['memberOf'] = [g.encode() for g in member_of]
                        out.append((dn, a))
                return out

        self.initialize = lambda uri: Conn(uri)


@pytest.fixture
def ldap_groups(monkeypatch):
    mod = FakeLdap()
    monkeypatch.setitem(sys.modules, 'ldap', mod)
    monkeypatch.setitem(sys.modules, 'ldap.filter', mod.filter)
    for k, v in (('ldap_connect', 'ldaps://dc1.example.com'), ('ldap_bind_dn', 'CN=svc,DC=example,DC=com'),
                 ('ldap_bind_dn_pwd', 'svc-pass'), ('ldap_searchbase', BASE), ('ldap_username_attr', 'sAMAccountName'),
                 ('ldap_username_domain_part', 'example.com'), ('ldap_admin_group', 'mlp_admins'),
                 ('ldap_operator_group', OPERATORS), ('ldap_group_membership', 'memberof'),
                 ('ldap_group_searchbase', f'OU=Groups,{BASE}'), ('ldap_default_role', 'none')):
        monkeypatch.setattr(settings, k, v)
    return mod


async def _login_role(client, name):
    res = await login(client, name, f'pw-{name}')
    body = await res.get_json()
    return res.status_code, body.get('role') or body.get('error_code')


@pytest.mark.parametrize('mode', ['memberof', 'nested', 'member'])
async def test_roles_from_groups(client, db, ldap_groups, monkeypatch, mode):
    monkeypatch.setattr(settings, 'ldap_group_membership', mode)
    assert await _login_role(client, 'anna') == (200, 'admin')
    assert await _login_role(client, 'otto') == (200, 'operator')
    # a group of the same name in another OU does not count (the name was resolved under LDAP_GROUP_SEARCHBASE)
    assert await _login_role(client, 'eve') == (403, 'NO_ROLE')
    assert await _login_role(client, 'bob') == (403, 'NO_ROLE')
    # nested groups only with the matching rule in chain
    assert await _login_role(client, 'nina') == ((200, 'operator') if mode == 'nested' else (403, 'NO_ROLE'))
    if mode == 'nested':
        assert any('1.2.840.113556.1.4.1941:=CN=mlp_operators,OU=Groups' in c[3] for c in ldap_groups.calls
                   if c[0] == 'search')


async def test_default_role_and_no_groups(client, db, ldap_groups, monkeypatch):
    monkeypatch.setattr(settings, 'ldap_default_role', 'operator')
    assert await _login_role(client, 'bob') == (200, 'operator')
    monkeypatch.setattr(settings, 'ldap_admin_group', '')
    monkeypatch.setattr(settings, 'ldap_operator_group', '')
    ldap_groups.calls.clear()
    assert await _login_role(client, 'bob') == (200, 'admin')         # no group configured: as before 2.8
    assert not any(c[0] == 'search' and 'objectClass=group' in c[3] for c in ldap_groups.calls)


async def test_ambiguous_group_name_is_refused(client, db, ldap_groups, monkeypatch, caplog):
    monkeypatch.setattr(settings, 'ldap_group_searchbase', '')        # both mlp_admins groups are under the base now
    assert await _login_role(client, 'anna') == (403, 'NO_ROLE')
    assert 'matches 2 groups' in caplog.text


async def test_role_is_rechecked(client, db, ldap_groups, monkeypatch):
    assert await _login_role(client, 'anna') == (200, 'admin')
    assert (await client.get('/api/admin/settings')).status_code == 200
    # removed from the admin group: nothing changes until the re-check is due ...
    ldap_groups.users['anna'] = ('pw-anna', f'CN=anna,OU=Staff,{BASE}', [OPERATORS])
    assert (await client.get('/api/admin/settings')).status_code == 200
    # ... LDAP down when it is due: the role stays for now
    monkeypatch.setattr(settings, 'role_recheck_minutes', 1)
    real_time = time.time
    monkeypatch.setattr(time, 'time', lambda: real_time() + 120)
    ldap_groups.down = True
    assert (await client.get('/api/admin/settings')).status_code == 200
    ldap_groups.down = False
    monkeypatch.setattr(time, 'time', lambda: real_time() + 240)
    assert (await client.get('/api/admin/settings')).status_code == 403            # now an operator
    data = await (await client.get('/api/session')).get_json()
    assert data['role'] == 'operator'
    # out of every group: the session ends
    ldap_groups.users['anna'] = ('pw-anna', f'CN=anna,OU=Staff,{BASE}', [])
    monkeypatch.setattr(time, 'time', lambda: real_time() + 400)
    assert (await client.get('/api/emails')).status_code == 401


async def test_group_settings_change_rechecks_at_once(client, db, ldap_groups, monkeypatch):
    assert await _login_role(client, 'otto') == (200, 'operator')
    monkeypatch.setattr(settings, 'ldap_operator_group', 'helpdesk')
    assert (await client.get('/api/emails')).status_code == 401


async def test_ldap_users_access_before_first_login(client, db, ldap_groups):
    await access.set_servers('ldap', 'otto', ['mx08'], 'test')
    assert await _login_role(client, 'otto') == (200, 'operator')
    body = await (await client.get('/api/emails?limit=100')).get_json()
    assert {d['host'] for d in body['result']} == {'mx08'}
    row = await access.get_row('ldap', 'OTTO')
    assert row['role'] == 'operator' and row['last_login']


async def test_ldap_check_endpoint(client, db, ldap_groups):
    assert await _login_role(client, 'anna') == (200, 'admin')
    res = await post(client, '/api/admin/ldap-test', {'login': 'otto'})
    body = await res.get_json()
    assert res.status_code == 200 and body['ok'] is True
    text = '\n'.join(body['lines'])
    assert 'member of the operator group' in text and 'role: operator' in text
    assert 'svc-pass' not in text
    assert (await post(client, '/api/admin/ldap-test', {'login': '*)(x'})).status_code == 400


async def test_admin_access_lists_ldap_users(client, db, ldap_groups):
    assert await _login_role(client, 'anna') == (200, 'admin')
    res = await post(client, '/api/admin/access/Future.User', {'servers': ['mx09']}, method='PUT')
    assert res.status_code == 200
    data = await (await client.get('/api/admin/access')).get_json()
    users = {u['login']: u for u in data['users']}
    assert data['auth_mode'] == 'ldap' and data['ldap_groups'] is True
    assert users['future.user']['servers'] == ['mx09'] and users['future.user']['last_login'] is None
    assert users['anna']['role'] == 'admin'
    # back to the default: a login that never logged in disappears (e.g. a typo), a real user stays listed
    assert (await post(client, '/api/admin/access/future.user', method='DELETE')).status_code == 204
    await post(client, '/api/admin/access/anna', {'servers': ['mx08']}, method='PUT')
    assert (await post(client, '/api/admin/access/anna', method='DELETE')).status_code == 204
    users = {u['login']: u for u in (await (await client.get('/api/admin/access')).get_json())['users']}
    assert 'future.user' not in users and users['anna']['default'] is True


async def test_session_ends_when_the_login_method_changes(app, db, user, ldap_groups, monkeypatch):
    """A local session is not valid under LDAP (and the other way round), even with no LDAP groups (= admin)."""
    monkeypatch.setattr(settings, 'ldap_admin_group', '')
    monkeypatch.setattr(settings, 'ldap_operator_group', '')
    monkeypatch.setattr(settings, 'ldap_connect', '')
    await auth.create_user('op.user', 'password123')
    await access.set_local_role('op.user', 'operator', None)
    local = app.test_client()
    assert (await login(local, 'op.user', 'password123')).status_code == 200
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://dc1.example.com')
    assert (await (await local.get('/api/session')).get_json())['authenticated'] is False
    assert (await local.get('/api/admin/settings')).status_code == 401

    ldap_client = app.test_client()
    assert await _login_role(ldap_client, 'otto') == (200, 'admin')
    monkeypatch.setattr(settings, 'ldap_connect', '')
    assert (await (await ldap_client.get('/api/session')).get_json())['authenticated'] is False
    assert (await ldap_client.get('/api/emails')).status_code == 401


async def test_ldap_filter_values_are_escaped():
    mod = FakeLdap()
    assert auth._norm_dn(' CN=A , OU=B,DC=x ') == 'cn=a,ou=b,dc=x'
    assert mod.filter.escape_filter_chars('a*b(c)') == r'a\2ab\28c\29'


async def test_ldap_check_endpoint_times_out(client, db, ldap_groups, monkeypatch):
    assert await _login_role(client, 'anna') == (200, 'admin')
    from mlp import admin_views
    monkeypatch.setattr(admin_views, '_ldap_check_limit', lambda: 0.3)
    monkeypatch.setattr(auth, 'ldap_diagnose', lambda *a, **k: time.sleep(1.5) or True)
    res = await post(client, '/api/admin/ldap-test', {'login': 'otto'})
    body = await res.get_json()
    assert res.status_code == 200 and body['ok'] is False
    assert 'do not answer in time' in body['lines'][-1]


UNIVERSAL_SECURITY, GLOBAL_SECURITY = -2147483640, -2147483646      # groupType of Active Directory


@pytest.mark.parametrize('operator_group', ['mlp_operators', OPERATORS])      # by name and by DN
async def test_ldaptest_warns_about_global_groups_on_a_global_catalog(db, ldap_groups, monkeypatch, caplog,
                                                                       operator_group):
    """A Global Catalog of another domain has no members of global groups: ldaptest says so (seen in the field)."""
    ldap_groups.groups[ADMINS]['type'] = UNIVERSAL_SECURITY
    ldap_groups.groups[OPERATORS]['type'] = GLOBAL_SECURITY
    monkeypatch.setattr(settings, 'ldap_operator_group', operator_group)
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://gc.example.com:3269')
    out = []
    auth.ldap_diagnose('otto', '', out=out.append)
    text = '\n'.join(out)
    assert '(universal group)' in text and '(global group)' in text
    warns = [x for x in out if 'WARN' in x]
    assert len(warns) == 1 and 'Global Catalog' in warns[0] and 'universal' in warns[0]
    # a domain controller (port 636): the same groups give no warning
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://dc1.example.com:636')
    out.clear()
    auth.ldap_diagnose('otto', '', out=out.append)
    assert not any('WARN' in x for x in out)


async def test_login_logs_the_global_catalog_warning_once(client, db, ldap_groups, monkeypatch, caplog):
    ldap_groups.groups[OPERATORS]['type'] = GLOBAL_SECURITY
    monkeypatch.setattr(settings, 'ldap_operator_group', 'mlp_operators')
    monkeypatch.setattr(settings, 'ldap_connect', 'ldaps://gc.example.com:3268')
    monkeypatch.setattr(auth, '_gc_warned', set())
    await _login_role(client, 'bob')
    await _login_role(client, 'bob')
    assert caplog.text.count('is a Global Catalog') == 1
