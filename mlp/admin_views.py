"""
Administration endpoints (2.8, admins only): settings panel, users and server access, LDAP check, Exchange Online
tenants (2.9), Microsoft Entra ID check (2.11).
Registered on the blueprint of :mod:`mlp.views` (same CSRF guard, request scope and error handling).
See docs/DESIGN-v2.md, "Administration".
"""
import asyncio
import logging
import re

from quart import Response, g, jsonify

from mlp import access, api, auth, config_store, entra, exchange_online, exo_tenants, settings
from mlp.settings_registry import GUID_RE
from mlp.core import distinct_values, get_rethink
from mlp.views import EMAILS_TABLE, _json_body, admin_required, bp

log = logging.getLogger(__name__)


# --- settings -----------------------------------------------------------------------------------

@bp.route('/api/admin/settings', methods=['GET'])
@admin_required
async def admin_settings():
    return jsonify(await config_store.describe())


@bp.route('/api/admin/settings', methods=['PUT'])
@admin_required
async def admin_settings_save():
    body = await _json_body()
    values = body.get('values', {})
    reset = body.get('reset', [])
    if not isinstance(values, dict) or not isinstance(reset, list):
        return api.error('INVALID_BODY', 'Expected {"values": {KEY: value}, "reset": [KEY]}.', 400)
    try:
        await config_store.save(values, reset, g.mlp_login)
    except config_store.SettingsError as e:
        return api.error('INVALID_SETTINGS', 'Some values are not valid.', 400, extra={'errors': e.errors})
    return jsonify(await config_store.describe())


# --- users and server access ---------------------------------------------------------------------

async def _known_hosts() -> list:
    db, conn, _ = await get_rethink()
    table = db.table(EMAILS_TABLE)
    hosts = await distinct_values(table, conn, 'host', lambda row: row['host'])
    return sorted(h for h in hosts if isinstance(h, str) and h)


async def _access_payload() -> dict:
    mode = auth.auth_mode()
    rows = {row['id']: row for row in await access.rows(mode)}
    users = []
    if mode == 'local':
        for u in await auth.list_users():
            row = rows.pop(access.access_id('local', u['login']), None)
            users.append(_user_entry(mode, u['login'], row, account=True))
    for row in rows.values():
        key = row['id'].split(':', 1)[-1]
        users.append(_user_entry(mode, row.get('login') or key, row, account=False, key=key))
    users.sort(key=lambda u: u['login'].lower())
    admin_only = list(settings.admin_only_servers or [])
    hosts = await _known_hosts()
    servers = [{'host': h, 'admin_only': h in admin_only, 'seen': True} for h in hosts]
    servers += [{'host': h, 'admin_only': True, 'seen': False} for h in admin_only if h not in hosts]
    return {
        'auth_mode': mode,
        'ldap_groups': auth.ldap_groups_configured() if mode == 'ldap' else None,
        'users': users,
        'servers': sorted(servers, key=lambda s: s['host'].lower()),
        'admin_only': admin_only,
        'default_access': settings.default_server_access,
    }


def _user_entry(mode: str, login: str, row, account: bool, key: str = None) -> dict:
    """``key`` = what the URLs of this user take: the login, the oid for Entra ID users."""
    servers = access.row_servers(row)
    if mode == 'local':
        role = access.local_role(row)
    elif mode == 'ldap' and not auth.ldap_groups_configured():
        role = 'admin'
    else:
        role = (row or {}).get('role')      # the role of the last login (groups decide)
    return {
        'login': login, 'key': key or login, 'mode': mode, 'role': role, 'account': account,
        'default': servers is access.DEFAULT,
        'servers': None if servers is access.DEFAULT else servers,
        'last_login': (row or {}).get('last_login'),
        'updated_at': (row or {}).get('updated_at'), 'updated_by': (row or {}).get('updated_by'),
    }


@bp.route('/api/admin/access', methods=['GET'])
@admin_required
async def admin_access():
    return jsonify(await _access_payload())


def _valid_login(login: str) -> bool:
    return isinstance(login, str) and bool(auth.LOGIN_RE.match(login))


UPN_RE = re.compile(r"^[A-Za-z0-9'._!#^~@-]{1,256}$")
"""Characters Entra ID allows in a user principal name (Graph user resource), or an object id"""


def _valid_key(mode: str, login: str) -> bool:
    if mode == 'entra':
        return isinstance(login, str) and bool(UPN_RE.match(login))
    return _valid_login(login)


async def _entra_key(login: str, resolve: bool):
    """``(oid, upn shown or None)`` of an Entra ID user given as an oid or a UPN. A UPN is looked up in the access
    rows first, then (``resolve``) through Graph; None when there is no such user. Raises AuthError (Graph)."""
    if GUID_RE.match(login):
        return login.lower(), None
    upn = login.lower()
    for row in await access.rows('entra'):
        if (row.get('login') or '').lower() == upn:
            return row['id'].split(':', 1)[-1], upn
    if not resolve:
        return None
    found = await entra.resolve_user(upn)
    return (found[0], found[1] or upn) if found and found[0] else None


@bp.route('/api/admin/access/<login>', methods=['PUT'])
@admin_required
async def admin_access_set(login):
    mode = auth.auth_mode()
    if not _valid_key(mode, login):
        return api.error('INVALID_ACCOUNT', 'Invalid login.', 400)
    body = await _json_body()
    if 'servers' not in body:
        return api.error('INVALID_BODY', 'Expected {"servers": null | [host, ...]}.', 400)
    try:
        servers = access.validate_servers(body['servers'])
    except ValueError as e:
        return api.error('INVALID_BODY', str(e), 400)
    if mode == 'local' and await auth.get_user(login) is None:
        return api.error('NOT_FOUND', 'No such account.', 404)
    if mode == 'entra':
        try:
            found = await _entra_key(login, resolve=True)
        except auth.AuthError as e:
            return api.error(e.error_code, e.message, e.status)
        if found is None:
            return api.error('NOT_FOUND', 'Microsoft Entra ID has no such user.', 404)
        oid, upn = found
        await access.set_servers(mode, oid, servers, g.mlp_login, display=upn)
        return jsonify({'login': upn or oid, 'key': oid, 'servers': servers})
    await access.set_servers(mode, login if mode == 'local' else login.lower(), servers, g.mlp_login)
    return jsonify({'login': login, 'servers': servers})


@bp.route('/api/admin/access/<login>', methods=['DELETE'])
@admin_required
async def admin_access_clear(login):
    mode = auth.auth_mode()
    if not _valid_key(mode, login):
        return api.error('INVALID_ACCOUNT', 'Invalid login.', 400)
    if mode == 'entra':
        found = await _entra_key(login, resolve=False)
        if found is None:
            return Response('', status=204)
        login = found[0]
    await access.clear_servers(mode, login, g.mlp_login)
    return Response('', status=204)


@bp.route('/api/admin/servers', methods=['PUT'])
@admin_required
async def admin_servers():
    body = await _json_body()
    values = {}
    if 'admin_only' in body:
        values['ADMIN_ONLY_SERVERS'] = body['admin_only']
    if 'default_access' in body:
        values['DEFAULT_SERVER_ACCESS'] = body['default_access']
    if not values:
        return api.error('INVALID_BODY', 'Expected {"admin_only": [...]} and/or {"default_access": "all"|"none"}.', 400)
    try:
        await config_store.save(values, [], g.mlp_login)
    except config_store.SettingsError as e:
        return api.error('INVALID_SETTINGS', 'Some values are not valid.', 400, extra={'errors': e.errors})
    return jsonify(await _access_payload())


# --- LDAP check ----------------------------------------------------------------------------------

def _ldap_check_limit() -> float:
    """Seconds to wait for the LDAP check: a few network timeouts (failover list, service bind, groups)."""
    return max(settings.ldap_timeout, 1) * 6 + 5


@bp.route('/api/admin/ldap-test', methods=['POST'])
@admin_required
async def admin_ldap_test():
    body = await _json_body()
    login = body.get('login')
    if not _valid_login(login):
        return api.error('INVALID_ACCOUNT', 'Login must be 3-64 characters: letters, digits, ".", "_", "@" or "-".', 400)
    lines = []
    limit = _ldap_check_limit()
    try:
        ok = await asyncio.wait_for(asyncio.to_thread(auth.ldap_diagnose, login, '', lines.append), timeout=limit)
    except asyncio.TimeoutError:
        ok = False
        lines.append(f'Stopped waiting after {limit:g} s: the LDAP servers do not answer in time.')
    log.info('LDAP check of %r run by %r: %s', login, g.mlp_login, 'ok' if ok else 'failed')
    return jsonify({'ok': bool(ok), 'lines': [ln for part in lines for ln in str(part).split('\n')]})


# --- Microsoft Entra ID check (2.11) ----------------------------------------------------------------

ENTRA_CHECK_LIMIT = 60
"""Seconds to wait for the Entra ID check (discovery, keys, Graph sign-in, groups, one user)"""


@bp.route('/api/admin/entra-test', methods=['POST'])
@admin_required
async def admin_entra_test():
    body = await _json_body()
    upn = body.get('upn') or ''
    if not isinstance(upn, str) or (upn and not UPN_RE.match(upn.strip())):
        return api.error('INVALID_ACCOUNT', 'Enter a user principal name such as jdoe@example.com.', 400)
    lines = []
    try:
        ok = await asyncio.wait_for(asyncio.to_thread(entra.diagnose, upn.strip(), lines.append),
                                    timeout=ENTRA_CHECK_LIMIT)
    except asyncio.TimeoutError:
        ok = False
        lines.append(f'Stopped waiting after {ENTRA_CHECK_LIMIT} s: Microsoft does not answer in time.')
    log.info('Microsoft Entra ID check%s run by %r: %s', f' of {upn!r}' if upn else '', g.mlp_login,
             'ok' if ok else 'failed')
    return jsonify({'ok': bool(ok), 'lines': [ln for part in lines for ln in str(part).split('\n')]})


# --- Exchange Online tenants (2.9) ----------------------------------------------------------------

TENANT_TEST_LIMIT = 90
"""Seconds to wait for the check of a tenant (sign-in, an hour of message trace, one header request)"""


def _tenant_error(e: Exception):
    if isinstance(e, exo_tenants.TenantError):
        return api.error('INVALID_TENANT', 'Some values are not valid.', 400, extra={'errors': e.errors})
    if isinstance(e, exo_tenants.Conflict):
        return api.error(e.code, str(e), 409)
    return api.error('NOT_FOUND', 'No such tenant in the panel.', 404)


_TENANT_ERRORS = (exo_tenants.TenantError, exo_tenants.Conflict, exo_tenants.NotFound)


def _valid_tenant_name(name: str) -> bool:
    return isinstance(name, str) and bool(exchange_online.NAME_RE.match(name))


@bp.route('/api/admin/exchange-online', methods=['GET'])
@admin_required
async def admin_exo():
    return jsonify(await exo_tenants.describe())


@bp.route('/api/admin/exchange-online/tenants', methods=['POST'])
@admin_required
async def admin_exo_create():
    body = await _json_body()
    try:
        return jsonify(await exo_tenants.create(body, g.mlp_login)), 201
    except _TENANT_ERRORS as e:
        return _tenant_error(e)


@bp.route('/api/admin/exchange-online/tenants/<name>', methods=['PUT'])
@admin_required
async def admin_exo_update(name):
    if not _valid_tenant_name(name):
        return api.error('NOT_FOUND', 'No such tenant in the panel.', 404)
    body = await _json_body()
    try:
        return jsonify(await exo_tenants.update(name, body, g.mlp_login))
    except _TENANT_ERRORS as e:
        return _tenant_error(e)


@bp.route('/api/admin/exchange-online/tenants/<name>', methods=['DELETE'])
@admin_required
async def admin_exo_delete(name):
    if not _valid_tenant_name(name):
        return api.error('NOT_FOUND', 'No such tenant in the panel.', 404)
    try:
        await exo_tenants.delete(name, g.mlp_login)
    except exo_tenants.NotFound as e:
        return _tenant_error(e)
    return Response('', status=204)


@bp.route('/api/admin/exchange-online/tenants/<name>/test', methods=['POST'])
@admin_required
async def admin_exo_test(name):
    if not _valid_tenant_name(name):
        return api.error('NOT_FOUND', 'No such tenant.', 404)
    try:
        tenant = await exo_tenants.effective(name)
    except exo_tenants.NotFound:
        return api.error('NOT_FOUND', 'No such tenant.', 404)
    except (ValueError, exchange_online.ConfigError) as e:
        return jsonify({'ok': False, 'lines': [f'ERROR: {e}']})
    lines = []
    if not settings.import_exchange_online:
        lines.append('IMPORT_EXCHANGE_ONLINE is off: the import does not run (checking the tenant anyway)')
    try:
        # the transport is looked up now (tests replace it)
        ok = await asyncio.wait_for(asyncio.to_thread(exchange_online.check_tenant, tenant, lines.append,
                                                      exchange_online.http_request, False),
                                    timeout=TENANT_TEST_LIMIT)
    except asyncio.TimeoutError:
        ok = False
        lines.append(f'Stopped waiting after {TENANT_TEST_LIMIT} s: Microsoft does not answer in time.')
    log.info('Exchange Online check of tenant %s run by %r: %s', tenant.name, g.mlp_login, 'ok' if ok else 'failed')
    return jsonify({'ok': bool(ok), 'lines': [ln for part in lines for ln in str(part).split('\n')]})


@bp.route('/api/admin/exchange-online/import', methods=['POST'])
@admin_required
async def admin_exo_import():
    body = await _json_body()
    try:
        await exo_tenants.import_from_file(body.get('names'), g.mlp_login)
    except exo_tenants.TenantError as e:
        return _tenant_error(e)
    return jsonify(await exo_tenants.describe())
