"""
Administration endpoints (2.8, admins only): settings panel, users and server access, LDAP check.
Registered on the blueprint of :mod:`mlp.views` (same CSRF guard, request scope and error handling).
See docs/DESIGN-v2.md, "Administration".
"""
import asyncio
import logging

from quart import Response, g, jsonify

from mlp import access, api, auth, config_store, settings
from mlp.core import get_rethink, run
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
    hosts = await run(table.distinct(index='host'), conn)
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
        users.append(_user_entry(mode, row.get('login') or row['id'].split(':', 1)[-1], row, account=False))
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


def _user_entry(mode: str, login: str, row, account: bool) -> dict:
    servers = access.row_servers(row)
    if mode == 'local':
        role = access.local_role(row)
    elif not auth.ldap_groups_configured():
        role = 'admin'
    else:
        role = (row or {}).get('role')      # the role of the last login (groups decide)
    return {
        'login': login, 'mode': mode, 'role': role, 'account': account,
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


@bp.route('/api/admin/access/<login>', methods=['PUT'])
@admin_required
async def admin_access_set(login):
    if not _valid_login(login):
        return api.error('INVALID_ACCOUNT', 'Invalid login.', 400)
    body = await _json_body()
    if 'servers' not in body:
        return api.error('INVALID_BODY', 'Expected {"servers": null | [host, ...]}.', 400)
    try:
        servers = access.validate_servers(body['servers'])
    except ValueError as e:
        return api.error('INVALID_BODY', str(e), 400)
    mode = auth.auth_mode()
    if mode == 'local' and await auth.get_user(login) is None:
        return api.error('NOT_FOUND', 'No such account.', 404)
    await access.set_servers(mode, login if mode == 'local' else login.lower(), servers, g.mlp_login)
    return jsonify({'login': login, 'servers': servers})


@bp.route('/api/admin/access/<login>', methods=['DELETE'])
@admin_required
async def admin_access_clear(login):
    if not _valid_login(login):
        return api.error('INVALID_ACCOUNT', 'Invalid login.', 400)
    await access.clear_servers(auth.auth_mode(), login, g.mlp_login)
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
