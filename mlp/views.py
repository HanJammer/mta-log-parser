"""
HTTP endpoints of MTA Log Parser 2.0: the JSON API (``/api/*``) and the single-page app shell.

The blueprint is registered under ``PATH_PREFIX`` by :func:`mlp.webui.create_app`.
See ``docs/DESIGN-v2.md`` ("HTTP API") for the contract.
"""
import html
import logging
import os
import time
from datetime import timedelta
from functools import wraps
from typing import Optional

from quart import Blueprint, Response, current_app, g, jsonify, request, session
from rethinkdb import r

from mlp import access, api, auth, config_store, settings, stats, threads, tokens
from mlp.core import distinct_values, get_rethink, host_service_index, message_key, run
from mlp.queries import (NO_SERVERS, THREAD_INDEX, FilterError, Filters, apply_filters, host_scope, host_scope_predicate,
                         parse_filters, parse_order, set_host_scope)
from mlp.security import client_ip, csrf_ok
from mlp import flows

log = logging.getLogger(__name__)

bp = Blueprint('mlp', __name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
SPA_INDEX = os.path.join(STATIC_DIR, 'app', 'index.html')
PREFIX_PLACEHOLDER = '__MLP_PREFIX__'
EMAILS_TABLE = 'sent_mail'


def _version() -> str:
    try:
        from mlp.main import VERSION
        return VERSION
    except Exception:  # pragma: no cover - the parser module is optional for the web app
        return 'unknown'


def _lockfile() -> str:
    return getattr(settings, 'lock_file', None) or 'processing.lock'


def _prefix() -> str:
    return current_app.config.get('MLP_PATH_PREFIX', '')


def _throttle():
    return current_app.extensions['mlp_login_throttle']


async def _json_body() -> dict:
    data = await request.get_json(silent=True)
    if not isinstance(data, dict):
        raise FilterError('Request body must be a JSON object.', 'INVALID_BODY')
    return data


def _str_field(body: dict, name: str) -> str:
    v = body.get(name)
    if not isinstance(v, str) or v == '':
        raise FilterError(f'Field {name!r} is required (non-empty string).', 'INVALID_BODY')
    return v


# --- session handling --------------------------------------------------------------------------

def _session_lifetime() -> int:
    return max(settings.session_lifetime_hours, 1) * 3600


_DIRECTORY = {'ldap': 'LDAP', 'entra': 'Microsoft Entra ID'}


async def _directory_session_role(mode: str, key: str) -> Optional[str]:
    """
    Role of an LDAP or Entra ID session: re-checked (LDAP: with the service account; Entra: through Graph) every
    ``ROLE_RECHECK_MINUTES`` and at once when the group settings changed. Directory unreachable: the known role stays,
    the next check a minute later. Entra: a changed UPN becomes the session's login.
    """
    name = _DIRECTORY[mode]
    role = session.get('role')
    fp = auth.group_fingerprint(mode)
    if not auth.groups_configured(mode):
        if role != 'admin' or session.get('rfp') != fp:
            session.update(role='admin', rfp=fp)
        return 'admin'
    now = time.time()
    period = max(settings.role_recheck_minutes, 1) * 60
    if role in access.ROLES and session.get('rfp') == fp and now - session.get('rchk', 0) < period:
        return role
    who = session.get('login') or key
    try:
        found, new, display = await auth.directory_role(mode, key)
    except auth.AuthError as e:
        if role in access.ROLES and session.get('rfp') == fp:
            session['rchk'] = int(now - period + 60)
            log.warning('%s role check of %r failed (%s) - keeping the role %s for now', name, who, e.error_code, role)
            return role
        log.warning('%s role check of %r failed (%s) after a settings change - ending the session', name, who,
                    e.error_code)
        return None
    if not found or new is None:
        log.info('%s role check: %r has no access any more - session ended', name, who)
        return None
    if new != role:
        log.info('%s role check: role of %r is now %s', name, who, new)
    session.update(role=new, rchk=int(now), rfp=fp)
    if display and display != session.get('login'):
        log.info('%s: %r is now called %r', name, session.get('login'), display)
        session['login'] = display
        try:
            await access.upsert(mode, key, {}, None, display)
        except Exception:       # never fail a request over the display name
            log.exception('Could not record the new name of %r', display)
    return new


async def current_login() -> Optional[str]:
    """
    Login of the authenticated user, or None. The session is dropped when it expired, the auth
    mode changed, (local accounts) the account was deleted or its password changed, or (LDAP, Entra ID) the
    periodic group check found no role any more. Also sets the user's role (``g.mlp_role``), the identity key
    (``g.mlp_key``: the login; the oid for Entra ID) and the servers the request may read
    (:func:`mlp.queries.set_host_scope`).
    """
    if 'mlp_login' in g:
        return g.mlp_login
    login = session.get('login')
    mode = session.get('auth')
    iat = session.get('iat')
    result, role, servers, key = None, None, access.DEFAULT, None
    if login and mode == auth.auth_mode() and isinstance(iat, (int, float)) and 0 <= time.time() - iat <= _session_lifetime():
        if mode == 'local':
            row = await auth.get_user(login)
            if row is not None and auth.password_version(row) == session.get('pwv'):
                arow = await access.get_row('local', login)
                result, role, servers, key = login, access.local_role(arow), access.row_servers(arow), login
        elif mode == 'ldap':
            role = await _directory_session_role('ldap', login)
            if role is not None:
                result, key = login, login
                servers = access.row_servers(await access.get_row('ldap', login))
        elif mode == 'entra' and isinstance(session.get('uid'), str) and session.get('uid'):
            key = session['uid']
            role = await _directory_session_role('entra', key)
            if role is not None:
                result = session.get('login') or key
                servers = access.row_servers(await access.get_row('entra', key))
    if result is None and session and set(session) != {'entra_pending'}:
        # an invalid session ends; a Microsoft sign-in in progress (another tab) stays
        pending = session.get('entra_pending')
        session.clear()
        if pending:
            session['entra_pending'] = pending
    g.mlp_login = result
    g.mlp_key = key if result is not None else None
    g.mlp_role = role if result is not None else None
    set_host_scope(access.scope_for(g.mlp_role, servers) if result is not None else NO_SERVERS)
    return result


def _start_session(login: str, row: dict = None, role: str = None, uid: str = None):
    """A new session (everything of the old one is dropped; the signed cookie changes completely)."""
    session.clear()
    session.permanent = True
    session['login'] = login
    session['auth'] = mode = auth.auth_mode()
    session['iat'] = int(time.time())
    if row is not None:
        session['pwv'] = auth.password_version(row)
    if auth.directory_mode(mode):
        session.update(role=role, rchk=int(time.time()), rfp=auth.group_fingerprint(mode))
    if mode == 'entra':
        session['uid'] = uid
    g.pop('mlp_login', None)


def login_required(f):
    @wraps(f)
    async def wrapper(*args, **kwargs):
        if await current_login() is None:
            return api.error('UNAUTHORIZED', 'Authentication required.', 401)
        return await f(*args, **kwargs)
    return wrapper


def admin_required(f):
    """Login and the role ``admin`` (checked on the server for every call)."""
    @wraps(f)
    async def wrapper(*args, **kwargs):
        if await current_login() is None:
            return api.error('UNAUTHORIZED', 'Authentication required.', 401)
        if g.mlp_role != 'admin':
            return api.error('FORBIDDEN', 'Administrators only.', 403)
        return await f(*args, **kwargs)
    return wrapper


def local_auth_only(f):
    @wraps(f)
    async def wrapper(*args, **kwargs):
        if auth.auth_mode() != 'local':
            return api.error('LOCAL_AUTH_ONLY', 'Accounts are managed in the directory (LDAP or Microsoft Entra ID).',
                             400)
        return await f(*args, **kwargs)
    return wrapper


@bp.before_request
async def _csrf_guard():
    if not csrf_ok(request.method, request.headers, request.mimetype):
        return api.error('CSRF_FAILED', 'State-changing requests need "Content-Type: application/json" and '
                                        '"X-Requested-With: mlp".', 403)


@bp.before_request
async def _request_context():
    # every request starts without access to any server; current_login() sets the user's servers (fail closed)
    set_host_scope(NO_SERVERS)
    # values changed in the administration panel (by another worker or the CLI) apply within seconds
    await config_store.refresh_quietly()
    cfg = current_app.config
    cfg['SESSION_COOKIE_SECURE'] = settings.session_cookie_secure
    cfg['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=max(settings.session_lifetime_hours, 1))


# --- session & accounts ------------------------------------------------------------------------

@bp.route('/api/session', methods=['GET'])
async def api_session():
    login = await current_login()
    mode = auth.auth_mode()
    needs_setup = mode == 'local' and await auth.count_users() == 0
    data = {
        'authenticated': login is not None,
        'login': login,
        'auth_mode': mode,
        'needs_setup': needs_setup,
        'version': _version(),
        'role': g.mlp_role if login is not None else None,
        # servers the user may see (null = all of them); never the admin-only list itself
        'servers': host_scope().hosts() if login is not None else None,
        'config': {'mail_domain': settings.mail_domain},
    }
    if login is not None:
        data['config'].update({
            'mta': settings.mta or 'postfix',
            'default_limit': settings.default_limit,
            'max_limit': settings.max_limit,
            'housekeeping_days': settings.housekeeping_days or None,
            'datetime_format': settings.datetime_format,
            'gui_max_log_period': settings.gui_max_log_period,
            'exclude_from_top_senders': [x.strip() for x in settings.exclude_from_top_senders.split(',') if x.strip()],
            'exclude_from_top_recipients': [x.strip() for x in settings.exclude_from_top_recipients.split(',') if x.strip()],
            'exclude_columns': list(settings.exclude_gui_columns),
            'api': tokens.state(g.mlp_role),
        })
    return jsonify(data)


@bp.route('/api/login', methods=['POST'])
async def api_login():
    if auth.auth_mode() == 'entra':
        return api.error('PASSWORD_LOGIN_DISABLED', 'Sign in with Microsoft.', 400)
    body = await _json_body()
    login, password = _str_field(body, 'login'), _str_field(body, 'password')
    if len(login) > 256 or len(password) > auth.PASSWORD_MAX_LEN:
        return api.error('INVALID_CREDENTIALS', 'Invalid login or password.', 401)

    ip = client_ip(request.remote_addr, request.headers.get('X-Forwarded-For'))
    wait = _throttle().retry_after(ip, login)
    if wait:
        return api.error('TOO_MANY_ATTEMPTS', 'Too many failed logins. Try again later.', 429,
                         headers={'Retry-After': str(wait)})
    row = None
    ldap_name = None
    role = None
    mode = auth.auth_mode()
    try:
        if mode == 'local':
            row = await auth.authenticate_local(login, password)
            ok = row is not None
            if ok:
                role = access.local_role(await access.get_row('local', row['id']))
        elif mode != 'ldap':        # never reached (entra is refused above): fail closed for an unknown mode
            return api.error('PASSWORD_LOGIN_DISABLED', 'Password login is not available.', 400)
        else:
            # the account name from the directory: the same person may type sAMAccountName or userPrincipalName
            res = await auth.authenticate_ldap_user(login, password)
            ok = res is not None
            if ok:
                ldap_name, role = res
    except auth.AuthError as e:
        return api.error(e.error_code, e.message, e.status)

    if not ok:
        _throttle().failure(ip, login)
        log.warning('Failed login for %r from %s', login, ip)
        return api.error('INVALID_CREDENTIALS', 'Invalid login or password.', 401)

    _throttle().success(ip, login)
    login = row['id'] if row is not None else (ldap_name or login)
    if role is None:
        log.warning('Login of %r from %s refused: in none of the LDAP groups of MLP', login, ip)
        return api.error('NO_ROLE', 'Your account has no access to this application.', 403)
    _start_session(login, row, role)
    await access.record_login(mode, login, role)
    log.info('Login of %r (%s) from %s', login, role, ip)
    return jsonify({'login': login, 'role': role})


@bp.route('/api/logout', methods=['POST'])
async def api_logout():
    session.clear()
    return Response('', status=204)


@bp.route('/api/setup', methods=['POST'])
@local_auth_only
async def api_setup():
    if await auth.count_users() > 0:
        return api.error('ALREADY_SET_UP', 'An account already exists.', 409)
    body = await _json_body()
    err = auth.validate_login(body.get('login')) or auth.validate_password(body.get('password'))
    if err:
        return api.error('INVALID_ACCOUNT', err, 400)
    if not await auth.create_user(body['login'], body['password']):
        return api.error('ALREADY_SET_UP', 'An account already exists.', 409)
    await access.set_local_role(body['login'], 'admin', None)
    _start_session(body['login'], await auth.get_user(body['login']))
    log.info('First account %r created from %s', body['login'],
             client_ip(request.remote_addr, request.headers.get('X-Forwarded-For')))
    return jsonify({'login': body['login']}), 201


async def _users_with_roles() -> list:
    users = await auth.list_users()
    roles = await access.local_roles([u['login'] for u in users])
    return [{'login': u['login'], 'role': roles[u['login']]} for u in users]


async def _admin_count() -> int:
    return sum(1 for u in await _users_with_roles() if u['role'] == 'admin')


def _role_field(body: dict, default=None) -> Optional[str]:
    role = body.get('role', default)
    if role is not None and role not in access.ROLES:
        raise FilterError(f'role must be one of {", ".join(access.ROLES)}.', 'INVALID_ACCOUNT')
    return role


@bp.route('/api/users', methods=['GET'])
@admin_required
@local_auth_only
async def api_users():
    return jsonify(await _users_with_roles())


@bp.route('/api/users', methods=['POST'])
@admin_required
@local_auth_only
async def api_users_create():
    body = await _json_body()
    err = auth.validate_login(body.get('login')) or auth.validate_password(body.get('password'))
    if err:
        return api.error('INVALID_ACCOUNT', err, 400)
    role = _role_field(body, 'operator')
    if not await auth.create_user(body['login'], body['password']):
        return api.error('USER_EXISTS', 'An account with this login already exists.', 409)
    await access.set_local_role(body['login'], role, g.mlp_login)
    log.info('Account %r (%s) created by %r', body['login'], role, g.mlp_login)
    return jsonify({'login': body['login'], 'role': role}), 201


@bp.route('/api/users/<login>', methods=['PUT'])
@login_required
@local_auth_only
async def api_users_update(login):
    body = await _json_body()
    role = _role_field(body)
    password = body.get('password')
    if g.mlp_role != 'admin' and (login != g.mlp_login or role is not None):
        return api.error('FORBIDDEN', 'Operators may only change their own password.', 403)
    if password is None and role is None:
        return api.error('INVALID_ACCOUNT', 'Give a new password and/or a role.', 400)
    err = auth.validate_password(password) if password is not None else None
    if err:
        return api.error('INVALID_ACCOUNT', err, 400)
    if await auth.get_user(login) is None:
        return api.error('NOT_FOUND', 'No such account.', 404)
    if role is not None:
        current = access.local_role(await access.get_row('local', login))
        if current == 'admin' and role != 'admin' and await _admin_count() <= 1:
            return api.error('LAST_ADMIN', 'The last administrator cannot lose the role.', 409)
        if current != role:
            await access.set_local_role(login, role, g.mlp_login)
    if password is not None:
        row = await auth.set_password(login, password)
        if login == g.mlp_login:
            session['pwv'] = auth.password_version(row)     # keep the own session, drop the others
        log.info('Password of account %r changed by %r', login, g.mlp_login)
    return jsonify({'login': login, 'role': access.local_role(await access.get_row('local', login))})


@bp.route('/api/users/<login>', methods=['DELETE'])
@admin_required
@local_auth_only
async def api_users_delete(login):
    if await auth.get_user(login) is None:
        return api.error('NOT_FOUND', 'No such account.', 404)
    if await auth.count_users() <= 1:
        return api.error('LAST_ACCOUNT', 'The last account cannot be deleted.', 409)
    if access.local_role(await access.get_row('local', login)) == 'admin' and await _admin_count() <= 1:
        return api.error('LAST_ADMIN', 'The last administrator cannot be deleted.', 409)
    await auth.delete_user(login)
    await access.delete_local(login)
    await tokens.delete_owner('local', login, g.mlp_login)
    log.info('Account %r deleted by %r', login, g.mlp_login)
    if login == g.mlp_login:
        session.clear()
    return Response('', status=204)


# --- emails ------------------------------------------------------------------------------------

async def _emails_table():
    db, conn, _ = await get_rethink()
    table = db.table(EMAILS_TABLE)
    indexes = set(await run(table.index_list(), conn)) | {'id'}
    return table, conn, indexes


def _int_arg(name: str, default: int, args=None) -> int:
    v = (request.args if args is None else args).get(name)
    if v in (None, ''):
        return default
    try:
        return int(v)
    except ValueError:
        raise FilterError(f'{name} must be an integer.', 'INVALID_PARAMETER')


async def visible_threads(table, conn, docs: list):
    """
    Users limited to some servers (2.8): ``thread_size`` / ``thread_first`` of the documents count only the entries
    they may see, so neither the "+N" of a thread nor its first entry tells anything about hidden servers.
    Unrestricted users keep the stored values.
    """
    scope = host_scope_predicate()
    if scope is None:
        return
    keys = {}
    for d in docs:
        k = message_key(d.get('message_id')) if (d.get('thread_size') or 1) > 1 else ''
        if k:
            keys.setdefault(k, []).append(d)
        elif 'thread_size' in d:
            d['thread_size'], d['thread_first'] = 1, True
    if not keys:
        return
    rows = await run(table.get_all(*keys, index='message_key').filter(scope).pluck('id', 'timestamp', 'message_id'),
                     conn)
    members = {}
    for row in rows:
        members.setdefault(message_key(row.get('message_id')), []).append(row)
    for k, ds in keys.items():
        visible = sorted(members.get(k, []), key=lambda row: threads._order({'t': row.get('timestamp'), 'id': row['id']}))
        first = visible[0]['id'] if visible else None
        for d in ds:
            d['thread_size'] = max(len(visible), 1)
            d['thread_first'] = first is None or d['id'] == first


def _ordered_page_query(table, flt, indexes, order: str, order_dir: str):
    """Filtered query in the requested order; ordering goes through the field's index."""
    if order == 'timestamp' and flt.unique and THREAD_INDEX in indexes and host_scope_predicate() is None:
        # one entry per mail in time order: the sparse index holds exactly those entries
        lo, hi = flt.ranges.get('timestamp', (None, None))
        idx = r.desc(THREAD_INDEX) if order_dir == 'desc' else THREAD_INDEX
        q = table.between(r.minval if lo is None else lo, r.maxval if hi is None else hi, index=THREAD_INDEX,
                          left_bound='closed', right_bound='closed').order_by(index=idx)
        pred = flt.row_predicate(skip_range='timestamp', skip_unique=True)
        return q.filter(pred) if pred is not None else q
    if order in indexes:
        idx = r.desc(order) if order_dir == 'desc' else order
        if order in flt.ranges:
            lo, hi = flt.ranges[order]
            q = table.between(r.minval if lo is None else lo, r.maxval if hi is None else hi,
                              index=order, left_bound='closed', right_bound='closed').order_by(index=idx)
            pred = flt.row_predicate(skip_range=order)
        else:
            q = table.order_by(index=idx)
            pred = flt.row_predicate()
        return q.filter(pred) if pred is not None else q
    # Only reachable if an index is missing: order in memory (bounded by RETHINK_ARR_LIMIT).
    q, _ = apply_filters(table, flt, indexes)
    key = (lambda row: row[order].default(None))
    return q.order_by(r.desc(key) if order_dir == 'desc' else key)


async def list_page(args, flt: Filters) -> dict:
    """
    One page of the filtered list (shared by ``/api/emails`` and ``/api/v1/messages``): ``{docs, count, offset, limit,
    total_pages}``; documents without ``lines`` and ``hops``, thread counts of the visible entries.
    """
    order, order_dir = parse_order(args)
    limit = _int_arg('limit', settings.default_limit, args)
    limit = settings.default_limit if limit <= 0 else min(limit, settings.max_limit)
    page = _int_arg('page', 0, args)
    offset = limit * (page - 1) if page > 0 else max(_int_arg('offset', 0, args), 0)

    table, conn, indexes = await _emails_table()
    count_q, _ = apply_filters(table, flt, indexes)
    count = await run(count_q.count(), conn)

    # Past the end: clamp to the last page like 1.x did.
    if offset >= count:
        offset = max(count - 1, 0) // limit * limit
    total_pages = max((count + limit - 1) // limit, 1)

    q = _ordered_page_query(table, flt, indexes, order, order_dir)
    docs = await run(q.skip(offset).limit(limit).without('lines', 'hops'), conn)
    await visible_threads(table, conn, docs)
    return {'docs': docs, 'count': count, 'offset': offset, 'limit': limit, 'total_pages': total_pages}


@bp.route('/api/emails', methods=['GET'])
@bp.route('/api/emails/', methods=['GET'])
@login_required
async def api_emails():
    """
    List of messages (without ``lines`` and ``hops``). See :mod:`mlp.queries` for the filter syntax, e.g.::

        /api/emails?status.code__eq=sent,deferred&host__eq=mx1&mail_to=example.com&timestamp__gt=2026-10-26T00:00:00Z
    """
    args = request.args
    res = await list_page(args, parse_filters(args))
    count, offset, limit = res['count'], res['offset'], res['limit']
    return jsonify({
        'error': False, 'result': res['docs'], 'count': count, 'remaining': max(count - offset, 0),
        'page': offset // limit + 1, 'total_pages': res['total_pages'],
    })


async def get_message(email_id: str) -> Optional[dict]:
    """One whole document, or None when it is missing or on a server the request may not see."""
    if not isinstance(email_id, str) or len(email_id) > 512:
        return None
    db, conn, _ = await get_rethink()
    doc = await run(db.table(EMAILS_TABLE).get(email_id), conn)
    if doc is None or not access.host_visible(doc.get('host')):     # a hidden server's message does not exist
        return None
    await visible_threads(db.table(EMAILS_TABLE), conn, [doc])
    return doc


@bp.route('/api/emails/<path:email_id>', methods=['GET'])
@login_required
async def api_email(email_id):
    doc = await get_message(email_id)
    if doc is None:
        return api.error('NOT_FOUND', 'No message with this id.', 404)
    return jsonify(doc)


STATUS_CODES = ('bounced', 'deferred', 'multiple', 'quarantined', 'reject', 'sent', 'unknown')
RELATED_LIMIT = 50


async def thread_of(email_id: str, include_self: bool = False, limit: int = RELATED_LIMIT):
    """
    The entries of the thread of ``email_id`` (same Message-ID: the same mail seen by another server, proxy or tenant)
    that the request may see, without ``lines``, ordered by time, then id: ``(entries, total)``, or None when the
    document is missing or hidden. Shared by ``/api/related`` and ``/api/v1/messages/<id>/thread``.
    """
    if not isinstance(email_id, str) or len(email_id) > 512:
        return None
    table, conn, indexes = await _emails_table()
    doc = await run(table.get(email_id).without('lines').default(None), conn)
    if doc is None or not access.host_visible(doc.get('host')):     # a hidden server's message does not exist
        return None
    key = message_key(doc.get('message_id'))
    if not key:
        if include_self:
            await visible_threads(table, conn, [doc])
            return [doc], 1
        return [], 0
    # no filters of its own, but whatever apply_filters adds centrally (access rules) applies here too
    q, _ = apply_filters(table.get_all(key, index='message_key'), Filters(), indexes)
    if not include_self:
        q = q.filter(r.row['id'].ne(email_id))
    total = await run(q.count(), conn)
    rows = await run(q.without('lines').order_by(lambda d: d['timestamp'].default(None), 'id')
                     .limit(limit), conn)
    await visible_threads(table, conn, rows)
    return rows, total


@bp.route('/api/related/<path:email_id>', methods=['GET'])
@login_required
async def api_related(email_id):
    """
    The other entries of the thread (same Message-ID): the same mail seen by another server, proxy or tenant. Whole
    documents without ``lines`` (thread rows of the list, message flow of the drawer), ordered by time, then id.
    """
    res = await thread_of(email_id)
    if res is None:
        return api.error('NOT_FOUND', 'No message with this id.', 404)
    rows, total = res
    return jsonify({'error': False, 'result': rows, 'total': total})


async def facets_data() -> dict:
    """Values for the filter pickers, limited to the servers the request may see."""
    table, conn, indexes = await _emails_table()

    async def distinct(index, getter):
        if index in indexes:
            vals = await distinct_values(table, conn, index, getter)
        else:  # pragma: no cover - indexes are created at startup
            vals = await run(table.map(getter).distinct(), conn)
        return sorted(v for v in vals if isinstance(v, str) and v != '')

    scope = host_scope()
    if not scope.unrestricted:
        # only the allowed servers' hosts and services; the status codes are a fixed vocabulary
        pairs = await host_services()
        return {
            'hosts': sorted({h for h, _ in pairs if h}),
            'statuses': list(STATUS_CODES),
            'services': sorted({s for _, s in pairs if s}),
        }
    return {
        'hosts': await distinct('host', lambda row: row['host'].default('')),
        'statuses': await distinct('status_code', lambda row: row['status']['code'].default('')),
        'services': await distinct('service', lambda row: row['service'].default('')),
    }


async def host_services() -> list:
    """``[(host, service), ...]`` pairs of the servers the request may see (index ``host_service``)."""
    table, conn, indexes = await _emails_table()
    pairs = await distinct_values(table, conn, 'host_service', host_service_index) if 'host_service' in indexes else []
    scope = host_scope()
    return [(p[0] if isinstance(p[0], str) else '', p[1] if isinstance(p[1], str) else '')
            for p in pairs if isinstance(p, list) and len(p) == 2 and scope.allows(p[0])]


@bp.route('/api/facets', methods=['GET'])
@login_required
async def api_facets():
    return jsonify(await facets_data())


@bp.route('/api/stats', methods=['GET'])
@login_required
async def api_stats():
    args = request.args
    flt = parse_filters(args, ignore=stats.STATS_PARAMS)
    table, conn, indexes = await _emails_table()
    if 'statuses' in args:
        return jsonify(await stats.status_count(table, conn, flt, indexes, str(args.get('statuses'))))
    for mode, fn in (('top_senders', stats.top_senders), ('top_recipients', stats.top_recipients),
                     ('top_relays', stats.top_relays), ('by_host', stats.by_host), ('timeline', stats.timeline)):
        if mode in args:
            return jsonify(await fn(table, conn, flt, indexes, args))
    return api.error('INVALID_STATS_MODE', 'Use one of: statuses, top_senders, top_recipients, top_relays, '
                                           'by_host, timeline.', 400)


@bp.route('/api/flows', methods=['GET'])
@login_required
async def api_flows():
    """Log sources and the mail between them (nodes and edges) for the filtered documents."""
    args = request.args
    flt = parse_filters(args)
    table, conn, indexes = await _emails_table()
    key = flows.cache_key(await current_login(), args)
    return jsonify(await flows.flows(table, conn, flt, indexes, key))


@bp.route('/api/process_check', methods=['GET'])
@bp.route('/api/process_check/', methods=['GET'])
async def process_check():
    """Unauthenticated on purpose (unchanged from 1.x): only says whether the importer is running."""
    if settings.gui_refresh_block:
        return {'processing': os.path.isfile(_lockfile())}
    return {'processing': False}


@bp.route('/api', methods=['GET', 'POST', 'PUT', 'DELETE'])
@bp.route('/api/<path:rest>', methods=['GET', 'POST', 'PUT', 'DELETE'])
async def api_not_found(rest=None):
    return api.error('NOT_FOUND', 'Unknown API endpoint.', 404)


# --- single-page app ---------------------------------------------------------------------------

def render_spa_index(prefix: str) -> Optional[str]:
    """``index.html`` of the SPA build with ``__MLP_PREFIX__`` replaced and the ``mlp-prefix`` meta tag injected."""
    try:
        with open(SPA_INDEX, 'r', encoding='utf-8') as fh:
            page = fh.read()
    except FileNotFoundError:
        return None
    page = page.replace(PREFIX_PLACEHOLDER, prefix)
    meta = f'<meta name="mlp-prefix" content="{html.escape(prefix, quote=True)}">'
    pos = page.lower().find('</head>')
    if pos >= 0:
        return page[:pos] + '    ' + meta + '\n' + page[pos:]
    return meta + page


@bp.route('/', methods=['GET'])
@bp.route('/<path:client_route>', methods=['GET'])
async def spa(client_route: str = ''):
    if client_route == 'static' or client_route.startswith('static/'):
        return api.error('NOT_FOUND', 'File not found.', 404)
    page = render_spa_index(_prefix())
    if page is None:
        return Response('The web UI is not built (mlp/static/app/index.html is missing).', status=503,
                        mimetype='text/plain')
    resp = Response(page, mimetype='text/html')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


# administration endpoints (2.8), API token management (2.10) and the Microsoft Entra ID sign-in (2.11) live in their own
# modules and register on this blueprint
from mlp import admin_views, entra_views, token_views  # noqa: E402,F401
