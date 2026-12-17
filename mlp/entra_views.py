"""
Microsoft Entra ID sign-in endpoints (2.11): ``GET /api/auth/entra/start`` and ``GET /api/auth/entra/callback``, both
plain browser navigations that answer with redirects. Registered on the blueprint of :mod:`mlp.views`.
See docs/DESIGN-v2.md, "Microsoft Entra ID sign-in".
"""
import asyncio
import logging
import time
import urllib.parse

from quart import redirect, request, session

from mlp import access, api, auth, entra, settings
from mlp.security import LoginThrottle, client_ip, is_trusted_proxy
from mlp.views import _prefix, _start_session, bp

log = logging.getLogger(__name__)

PENDING_KEY = 'entra_pending'
CODE_MAX = 8192

_starts = LoginThrottle(max_failures=entra.MAX_STARTS_PER_IP, max_failures_ip=entra.MAX_STARTS_PER_IP,
                        window=entra.FLOW_TTL)
"""every started sign-in counts, per client address (per worker process)"""


def _ip() -> str:
    return client_ip(request.remote_addr, request.headers.get('X-Forwarded-For'))


def redirect_uri() -> str:
    """``ENTRA_REDIRECT_URI``, else built from the request: the scheme from ``X-Forwarded-Proto`` only when the
    connection comes from a trusted proxy (a client cannot choose it), the Host header and ``PATH_PREFIX``. A forged
    Host header only yields a redirect URI Entra refuses (it must match a registered one exactly)."""
    if settings.entra_redirect_uri:
        return settings.entra_redirect_uri.strip()
    scheme = request.scheme
    proto = (request.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
    if proto in ('http', 'https') and is_trusted_proxy(request.remote_addr):
        scheme = proto
    return f'{scheme}://{request.host}{_prefix()}{entra.CALLBACK_PATH}'


def _to_login(code: str, next_path: str = '/'):
    q = {'error': code}
    if next_path and next_path != '/':
        q['next'] = next_path
    return redirect(f'{_prefix()}/login?{urllib.parse.urlencode(q)}')


@bp.route(entra.START_PATH, methods=['GET'])
async def entra_start():
    if auth.auth_mode() != 'entra':
        return api.error('NOT_FOUND', 'Unknown API endpoint.', 404)
    next_path = entra.safe_next(request.args.get('next'))
    missing = entra.missing_settings()
    if missing:
        log.error('Microsoft Entra ID sign-in is not configured: %s missing or invalid (run.sh entratest)',
                  ', '.join(missing))
        return _to_login('ENTRA_CONFIG_ERROR', next_path)
    ip = _ip()
    if _starts.retry_after(ip, '') > 0:
        log.warning('Microsoft Entra ID sign-in refused for %s: more than %d started within %d s', ip,
                    entra.MAX_STARTS_PER_IP, entra.FLOW_TTL)
        return _to_login('ENTRA_BUSY', next_path)
    _starts.failure(ip, '')
    try:
        state, url = await entra.create_flow(next_path, redirect_uri())
    except entra.Busy:
        log.warning('Microsoft Entra ID sign-in refused for %s: %d sign-ins are pending', ip, entra.MAX_FLOWS)
        return _to_login('ENTRA_BUSY', next_path)
    pending = [x for x in session.get(PENDING_KEY) or [] if isinstance(x, str)]
    session[PENDING_KEY] = pending[-(entra.MAX_PENDING_PER_BROWSER - 1):] + [entra.state_id(state)]
    return redirect(url)


@bp.route(entra.CALLBACK_PATH, methods=['GET'])
async def entra_callback():
    if auth.auth_mode() != 'entra':
        return api.error('NOT_FOUND', 'Unknown API endpoint.', 404)
    args = request.args
    ip = _ip()
    state = args.get('state') or ''
    error = (args.get('error') or '')[:80]

    # the state must belong to this browser (cookie) and to a pending sign-in (database, removed now: single use)
    sid = entra.state_id(state)
    pending = [x for x in session.get(PENDING_KEY) or [] if isinstance(x, str)]
    flow = None
    if state and sid in pending:
        pending.remove(sid)
        if pending:
            session[PENDING_KEY] = pending
        else:
            session.pop(PENDING_KEY, None)
        flow = await entra.take_flow(state)
    if error:
        # Microsoft's description goes to the log only: free text from a URL is never shown on the page
        desc = ' '.join((args.get('error_description') or '').split())[:300]
        log.warning('Microsoft Entra ID sign-in from %s returned %s: %s', ip, error, desc)
        return _to_login('ENTRA_DENIED' if error == 'access_denied' else 'ENTRA_ERROR', (flow or {}).get('next', '/'))
    if flow is None:
        log.warning('Microsoft Entra ID sign-in from %s: unknown, used or foreign state', ip)
        return _to_login('ENTRA_STATE_INVALID')
    next_path = entra.safe_next(flow.get('next'))
    if time.time() - float(flow.get('created') or 0) > entra.FLOW_TTL:
        log.warning('Microsoft Entra ID sign-in from %s came back too late', ip)
        return _to_login('ENTRA_STATE_EXPIRED', next_path)
    if flow.get('fp') != entra.flow_fingerprint():
        log.warning('Microsoft Entra ID sign-in from %s: tenant or application changed meanwhile', ip)
        return _to_login('ENTRA_STATE_INVALID', next_path)
    code = args.get('code') or ''
    if not code or len(code) > CODE_MAX:
        log.warning('Microsoft Entra ID sign-in from %s came back without an authorization code', ip)
        return _to_login('ENTRA_ERROR', next_path)
    if entra.missing_settings():
        return _to_login('ENTRA_CONFIG_ERROR', next_path)

    try:
        id_token = await asyncio.to_thread(entra.redeem_code, code, flow['verifier'], flow['redirect_uri'])
        claims = await asyncio.to_thread(entra.verify_id_token, id_token, flow['nonce'])
    except entra.EntraError as e:
        log.warning('Microsoft Entra ID sign-in from %s failed: %s', ip, e.message)
        return _to_login('ENTRA_UNREACHABLE' if e.kind == 'unreachable' else 'ENTRA_ERROR', next_path)
    except entra.TokenInvalid as e:
        log.warning('Microsoft Entra ID sign-in from %s refused: id_token %s', ip, e.reason)
        return _to_login('ENTRA_WRONG_TENANT' if e.wrong_tenant else 'ENTRA_TOKEN_INVALID', next_path)

    oid = str(claims['oid']).lower()
    try:
        res = await entra.lookup(oid)
    except auth.AuthError:
        return _to_login('ENTRA_UNREACHABLE', next_path)
    upn = res.upn or str(claims.get('preferred_username') or '').strip().lower() or oid
    if not res.found or not res.enabled or res.role not in access.ROLES:
        why = 'not found in Graph' if not res.found else 'account disabled' if not res.enabled else 'in none of the groups'
        log.warning('Microsoft Entra ID sign-in of %r from %s refused: %s', upn, ip, why)
        return _to_login('NO_ROLE', next_path)
    _start_session(upn, None, res.role, uid=oid)
    await access.record_login('entra', oid, res.role, display=upn)
    log.info('Login of %r (%s, Microsoft Entra ID) from %s', upn, res.role, ip)
    return redirect(_prefix() + next_path)
